"""Step 6 M3: Read-only SQLite evaluator candidate exporter with deterministic PII redaction."""

from __future__ import annotations

import argparse
from contextlib import closing
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

from .eval_schema import normalize_match_text
from .shared import atomic_write_text

_UTC8 = timezone(timedelta(hours=8))

CANDIDATE_STAGE_PATHS: tuple[str, ...] = (
    "tier2_fallback",
    "clarify_limit_fallback",
    "tier2_error_fallback",
    "decision_clarify",
    "tier2_clarify",
    "reopened_closed_case_followup",
)
_CANDIDATE_STAGE_PATH_SET = frozenset(CANDIDATE_STAGE_PATHS)

_CLARIFY_STAGE_PATHS = frozenset({"decision_clarify", "tier2_clarify"})
_STAFF_STAGE_PATHS = frozenset(
    {
        "clarify_limit_fallback",
        "reopened_closed_case_followup",
        "decision_staff",
        "tier2_staff",
        "tier2_error_fallback",
        "tier2_unavailable_fallback",
        "staff_case_appended",
    }
)
_ANSWER_STAGE_PATHS = frozenset(
    {"exact_alias", "decision_preset", "tier2_short", "tier2_long"}
)
_ABSTAIN_STAGE_PATHS = frozenset({"tier2_fallback", "decision_unknown_fallback"})

_TRIAGE_FEEDBACK_TO_ACTION: dict[str, str] = {
    "tier1_preset": "answer",
    "tier2_rag": "answer",
    "staff_action": "staff",
    "feedback": "feedback",
    "vague_complaint": "vague_complaint",
    "greeting": "greeting",
    "unknown": "abstain",
    "corpus_gap": "abstain",
    "false_alarm": "staff",
}

# Preserve legitimate STU library phone numbers (0754-8650xxxx / 8650xxxx).
_LIB_PHONE_RE = re.compile(r"(?<!\d)(?:0754[-—―\s]*)?8650[-—―\s]?\d{4}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_OPENID_RE = re.compile(r"(?<![A-Za-z0-9_-])o[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
_MOBILE_PHONE_RE = re.compile(
    r"(?<!\d)(?:1[3-9]\d{9}|1[3-9]\d-\d{4}-\d{4}|1[3-9]\d \d{4} \d{4}|1[3-9]\d-\d{8})(?!\d)"
)
_LONG_ID_RE = re.compile(r"(?<!\d)(?:\d{17}[Xx](?![A-Za-z0-9])|\d{8,18})(?!\d)")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")

CSV_FIELDNAMES: tuple[str, ...] = (
    "candidate_id",
    "question",
    "date_bucket",
    "suggested_action",
    "review_status",
    "sources",
    "candidate_reasons",
    "stage_paths",
    "min_confidence",
    "redaction_tags",
    "occurrence_count",
)


def redact_eval_text(
    text: str,
    *,
    policy_catalog: Any = None,
) -> tuple[str, tuple[str, ...]]:
    """Deterministically scrub PII while preserving STU library phone numbers.

    Returns ``(redacted_text, sorted_unique_tags)``.
    """
    working = text or ""
    if not working:
        return "", ()

    tags: set[str] = set()

    def _apply(pattern: re.Pattern[str], replacement: str, tag: str) -> None:
        nonlocal working
        updated, count = pattern.subn(replacement, working)
        if count > 0:
            working = updated
            tags.add(tag)

    # Order matters: emails & OpenIDs first, then 11-digit mobiles (including hyphen/space
    # separated forms like 138-86502958) BEFORE stashing STU library 8650xxxx landlines,
    # then 8-18 digit IDs.
    _apply(_EMAIL_RE, "[REDACTED_EMAIL]", "email")
    _apply(_OPENID_RE, "[REDACTED_OPENID]", "openid")
    _apply(_MOBILE_PHONE_RE, "[REDACTED_PHONE]", "mobile_phone")

    # Stash STU library phone numbers with a collision-free sentinel before scrubbing long IDs.
    sentinel_base = "\x1fLIBPHONE_"
    while sentinel_base in working:
        sentinel_base += "X"

    preserve_phone_regexes = (
        policy_catalog.preset_and_redaction_guardrails.eval_preserve_phone_regexes
        if policy_catalog is not None
        else (_LIB_PHONE_RE,)
    )
    stashed: dict[str, str] = {}

    def _stash_lib_phone(match: re.Match[str]) -> str:
        token = f"{sentinel_base}{len(stashed)}\x1f"
        stashed[token] = match.group(0)
        return token

    for rx in preserve_phone_regexes:
        working = rx.sub(_stash_lib_phone, working)
    _apply(_LONG_ID_RE, "[REDACTED_ID]", "long_id")

    for token, original in stashed.items():
        working = working.replace(token, original)

    return working, tuple(sorted(tags))


def _epoch_to_utc8_date_bucket(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(float(epoch_seconds), tz=_UTC8).strftime("%Y-%m-%d")


def _suggest_action(
    *,
    sources: set[str],
    stage_paths: set[str],
    preferred_action: str = "",
) -> str:
    if preferred_action:
        return preferred_action
    if "preset_drafts" in sources:
        return "answer"
    if stage_paths & _ABSTAIN_STAGE_PATHS:
        return "abstain"
    if stage_paths & _CLARIFY_STAGE_PATHS:
        return "clarify"
    if (stage_paths & _STAFF_STAGE_PATHS) or ("staff_cases" in sources):
        return "staff"
    if stage_paths & _ANSWER_STAGE_PATHS:
        return "answer"
    return "staff"


@dataclass
class _CandidateAccumulator:
    candidate_id: str
    question: str
    latest_epoch: float
    date_bucket: str
    sources: set[str] = field(default_factory=set)
    candidate_reasons: set[str] = field(default_factory=set)
    stage_paths: set[str] = field(default_factory=set)
    redaction_tags: set[str] = field(default_factory=set)
    min_confidence: float | None = None
    occurrence_count: int = 0
    preferred_action: str = ""

    def observe(
        self,
        *,
        epoch_ts: float,
        source: str,
        reasons: list[str],
        stage_path: str = "",
        confidence: float | None = None,
        tags: tuple[str, ...] = (),
        preferred_action: str = "",
    ) -> None:
        self.occurrence_count += 1
        self.sources.add(source)
        self.candidate_reasons.update(r for r in reasons if r)
        # Feedback arrives newest first, so keep the first explicit correction.
        if preferred_action and not self.preferred_action:
            self.preferred_action = preferred_action
        if stage_path:
            self.stage_paths.add(stage_path)
        if tags:
            self.redaction_tags.update(tags)
        if epoch_ts >= self.latest_epoch:
            self.latest_epoch = epoch_ts
            self.date_bucket = _epoch_to_utc8_date_bucket(epoch_ts)
        if confidence is not None:
            conf_val = round(float(confidence), 4)
            if self.min_confidence is None or conf_val < self.min_confidence:
                self.min_confidence = conf_val

    def to_record(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "question": self.question,
            "date_bucket": self.date_bucket,
            "suggested_action": _suggest_action(
                sources=self.sources,
                stage_paths=self.stage_paths,
                preferred_action=self.preferred_action,
            ),
            "review_status": "draft",
            "sources": sorted(self.sources),
            "candidate_reasons": sorted(self.candidate_reasons),
            "stage_paths": sorted(self.stage_paths),
            "min_confidence": self.min_confidence,
            "redaction_tags": sorted(self.redaction_tags),
            "occurrence_count": self.occurrence_count,
        }


def _sanitize_csv_cell(val: object) -> str:
    """Neutralize spreadsheet formula injection in CSV text cells."""
    text = "" if val is None else str(val)
    if not text:
        return ""
    if text.startswith(_CSV_FORMULA_PREFIXES) or text.lstrip(" \t\r\n").startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def _format_records_jsonl(records: list[dict[str, Any]]) -> str:
    if not records:
        return ""
    return "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)


def _format_records_csv(records: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=list(CSV_FIELDNAMES), lineterminator="\n"
    )
    writer.writeheader()
    for rec in records:
        writer.writerow(
            {
                "candidate_id": _sanitize_csv_cell(rec["candidate_id"]),
                "question": _sanitize_csv_cell(rec["question"]),
                "date_bucket": _sanitize_csv_cell(rec["date_bucket"]),
                "suggested_action": _sanitize_csv_cell(rec["suggested_action"]),
                "review_status": _sanitize_csv_cell(rec["review_status"]),
                "sources": _sanitize_csv_cell(";".join(rec["sources"])),
                "candidate_reasons": _sanitize_csv_cell(";".join(rec["candidate_reasons"])),
                "stage_paths": _sanitize_csv_cell(";".join(rec["stage_paths"])),
                "min_confidence": (
                    ""
                    if rec["min_confidence"] is None
                    else f"{rec['min_confidence']:.4f}"
                ),
                "redaction_tags": _sanitize_csv_cell(";".join(rec["redaction_tags"])),
                "occurrence_count": rec["occurrence_count"],
            }
        )
    return buf.getvalue()


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(row["name"]) for row in rows}



def _iter_rows(cursor: sqlite3.Cursor, limit: int):
    batch_size = min(256, limit)
    while rows := cursor.fetchmany(batch_size):
        yield from rows


def _is_ignored_event_sql(inbound_cols: set[str], event_ref: str) -> str:
    if not {"seq", "ignored_at_epoch"} <= inbound_cols:
        return "0"
    return (
        "EXISTS (SELECT 1 FROM inbound_events AS ignored_ie "
        f"WHERE ignored_ie.seq = {event_ref} AND ignored_ie.ignored_at_epoch IS NOT NULL)"
    )


def _is_ignored_batch_sql(
    conn: sqlite3.Connection,
    tables: set[str],
    inbound_cols: set[str],
    batch_ref: str,
) -> str:
    if "ignored_at_epoch" not in inbound_cols:
        return "0"
    checks: list[str] = []
    if "batch_id" in inbound_cols:
        checks.append(
            "EXISTS (SELECT 1 FROM inbound_events AS ignored_ie "
            f"WHERE ignored_ie.batch_id = {batch_ref} "
            "AND ignored_ie.ignored_at_epoch IS NOT NULL)"
        )
    batch_cols = _table_columns(conn, "batch_messages") if "batch_messages" in tables else set()
    if {"seq", "ignored_at_epoch"} <= inbound_cols and {"batch_id", "event_seq"} <= batch_cols:
        checks.append(
            "EXISTS (SELECT 1 FROM batch_messages AS ignored_bm "
            "JOIN inbound_events AS ignored_ie ON ignored_ie.seq = ignored_bm.event_seq "
            f"WHERE ignored_bm.batch_id = {batch_ref} "
            "AND ignored_ie.ignored_at_epoch IS NOT NULL)"
        )
    return f"({' OR '.join(checks)})" if checks else "0"


def _not_ignored_case_sql(
    conn: sqlite3.Connection,
    tables: set[str],
    inbound_cols: set[str],
    case_ref: str,
) -> str:
    if "staff_cases" not in tables:
        return "1"
    case_cols = _table_columns(conn, "staff_cases")
    case_checks: list[str] = []
    if {"case_id", "status"} <= case_cols:
        case_checks.append("blocked.status = 'ignored'")
    if "source_batch_id" in case_cols:
        case_checks.append(_is_ignored_batch_sql(conn, tables, inbound_cols, "blocked.source_batch_id"))
    if "source_event_seq" in case_cols:
        case_checks.append(_is_ignored_event_sql(inbound_cols, "blocked.source_event_seq"))
    ignored_checks: list[str] = []
    if case_checks:
        ignored_checks.append(
            "EXISTS (SELECT 1 FROM staff_cases AS blocked "
            f"WHERE blocked.case_id = {case_ref} AND ({' OR '.join(case_checks)}))"
        )
    if {"staff_case_id", "ignored_at_epoch"} <= inbound_cols:
        ignored_checks.append(
            f"({case_ref} IS NOT NULL AND {case_ref} IN ("
            "SELECT staff_case_id FROM inbound_events "
            "WHERE ignored_at_epoch IS NOT NULL AND staff_case_id IS NOT NULL))"
        )
    if "staff_case_messages" in tables:
        msg_cols = _table_columns(conn, "staff_case_messages")
        message_checks: list[str] = []
        if "batch_id" in msg_cols:
            message_checks.append(_is_ignored_batch_sql(conn, tables, inbound_cols, "scm.batch_id"))
        if "event_seq" in msg_cols:
            message_checks.append(_is_ignored_event_sql(inbound_cols, "scm.event_seq"))
        if message_checks:
            ignored_checks.append(
                "EXISTS (SELECT 1 FROM staff_case_messages AS scm "
                f"WHERE scm.case_id = {case_ref} AND ({' OR '.join(message_checks)}))"
            )
    if not ignored_checks:
        return "1"
    return f"NOT ({' OR '.join(ignored_checks)})"


def export_eval_candidates(
    *,
    db_path: Path,
    out_path: Path,
    days: int = 7,
    limit: int = 100,
    min_confidence_threshold: float = 0.75,
    now_epoch: float | None = None,
    policy_catalog: Any = None,
) -> dict[str, Any]:
    """Read-only export of redacted, deduplicated evaluation candidates from SQLite."""
    if days <= 0:
        raise ValueError("days must be positive")
    if limit <= 0:
        raise ValueError("limit must be positive")
    conf_threshold = float(min_confidence_threshold)
    if not 0.0 <= conf_threshold <= 1.0:
        raise ValueError("min-confidence must be between 0 and 1")

    db_file = Path(db_path)
    out_file = Path(out_path)
    if not db_file.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_file}")
    if out_file.resolve() == db_file.resolve():
        raise ValueError("Export output path must differ from the SQLite database path")

    now_val = float(time.time() if now_epoch is None else now_epoch)
    cutoff_epoch = now_val - float(days) * 86400.0

    uri = f"{db_file.resolve().as_uri()}?mode=ro"
    accumulators: dict[str, _CandidateAccumulator] = {}
    deduped_skipped = 0

    def _record_observation(
        *,
        raw_text: str,
        epoch_ts: float,
        source: str,
        reasons: list[str],
        stage_path: str = "",
        confidence: float | None = None,
        preferred_action: str = "",
    ) -> None:
        nonlocal deduped_skipped
        cleaned = (raw_text or "").strip()
        if not cleaned:
            return
        scrubbed, tags = redact_eval_text(cleaned, policy_catalog=policy_catalog)
        scrubbed = scrubbed.strip()
        norm_key = normalize_match_text(scrubbed)
        if not norm_key:
            return

        acc = accumulators.get(norm_key)
        if acc is None:
            cand_id = f"cand_{hashlib.sha256(norm_key.encode('utf-8')).hexdigest()[:12]}"
            acc = _CandidateAccumulator(
                candidate_id=cand_id,
                question=scrubbed,
                latest_epoch=float(epoch_ts),
                date_bucket=_epoch_to_utc8_date_bucket(epoch_ts),
            )
            accumulators[norm_key] = acc
        else:
            deduped_skipped += 1

        acc.observe(
            epoch_ts=float(epoch_ts),
            source=source,
            reasons=reasons,
            stage_path=stage_path,
            confidence=confidence,
            tags=tags,
            preferred_action=preferred_action,
        )

    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("BEGIN")
        tables = _existing_tables(conn)
        inbound_cols = _table_columns(conn, "inbound_events") if "inbound_events" in tables else set()
        batch_cols = _table_columns(conn, "batch_messages") if "batch_messages" in tables else set()
        if (
            {"seq", "ignored_at_epoch"} <= inbound_cols
            and {"batch_id", "event_seq", "received_at_epoch", "text_content"} <= batch_cols
        ):
            conn.create_function(
                "eval_export_nonblank",
                1,
                lambda text: int(bool(text and str(text).strip())),
                deterministic=True,
            )
            ignored_text = """COALESCE((
                SELECT group_concat(text_content, char(10))
                FROM (
                    SELECT bm.text_content
                    FROM batch_messages AS bm
                    JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                    WHERE bm.batch_id = tr.batch_id
                      AND ie.ignored_at_epoch IS NULL
                      AND eval_export_nonblank(bm.text_content)
                    ORDER BY bm.received_at_epoch, bm.event_seq
                )
            ), '')"""
        else:
            ignored_text = "''"
        ignored_batch = _is_ignored_batch_sql(conn, tables, inbound_cols, "tr.batch_id")
        merged_text_expr = f"CASE WHEN {ignored_batch} THEN {ignored_text} ELSE mb.merged_text END"

        if "triage_runs" in tables and "merge_batches" in tables:
            placeholders = ", ".join("?" for _ in CANDIDATE_STAGE_PATHS)
            tr_cols = _table_columns(conn, "triage_runs")
            mb_cols = _table_columns(conn, "merge_batches")
            extra_clauses: list[str] = []

            if "staff_cases" in tables and {"case_id", "status"} <= _table_columns(
                conn, "staff_cases"
            ):
                for col_set, ref_expr in (
                    (tr_cols, "tr.staff_case_id"),
                    (mb_cols, "mb.staff_case_id"),
                ):
                    if "staff_case_id" in col_set:
                        extra_clauses.append(
                            _not_ignored_case_sql(conn, tables, inbound_cols, ref_expr)
                        )

            extra_where = "".join(
                f"\n                  AND {clause}" for clause in extra_clauses
            )
            rows = conn.execute(
                f"""
                SELECT
                    tr.stage_path,
                    tr.decision_confidence,
                    tr.created_at_epoch,
                    tr.batch_id,
                    {merged_text_expr} AS merged_text
                FROM triage_runs AS tr
                LEFT JOIN merge_batches AS mb ON tr.batch_id = mb.batch_id
                WHERE tr.created_at_epoch >= ?
                  AND (
                      tr.stage_path IN ({placeholders})
                      OR (tr.decision_confidence IS NOT NULL AND tr.decision_confidence < ?)
                  ){extra_where}
                ORDER BY tr.created_at_epoch DESC, tr.run_id DESC
                """,
                (cutoff_epoch, *CANDIDATE_STAGE_PATHS, conf_threshold),
            )
            for row in _iter_rows(rows, limit):
                merged_text = row["merged_text"]
                if not isinstance(merged_text, str) or not merged_text.strip():
                    continue
                stage_path = str(row["stage_path"] or "").strip()
                conf_raw = row["decision_confidence"]
                conf_val = float(conf_raw) if conf_raw is not None else None
                reasons: list[str] = []
                if stage_path in _CANDIDATE_STAGE_PATH_SET:
                    reasons.append(stage_path)
                if conf_val is not None and conf_val < conf_threshold:
                    reasons.append("low_confidence")
                _record_observation(
                    raw_text=merged_text,
                    epoch_ts=float(row["created_at_epoch"]),
                    source="triage_runs",
                    reasons=reasons,
                    stage_path=stage_path,
                    confidence=conf_val,
                )

            if "triage_feedback" in tables:
                fb_rows = conn.execute(
                    f"""
                    SELECT
                        tf.expected_route,
                        tf.updated_at_epoch,
                        tr.stage_path,
                        tr.decision_confidence,
                        tr.batch_id,
                        {merged_text_expr} AS merged_text
                    FROM triage_feedback AS tf
                    JOIN triage_runs AS tr ON tr.run_id = tf.run_id
                    LEFT JOIN merge_batches AS mb ON tr.batch_id = mb.batch_id
                    WHERE tf.updated_at_epoch >= ?
                      AND tf.expected_route <> 'ok'{extra_where}
                    ORDER BY tf.updated_at_epoch DESC, tf.run_id DESC
                    """,
                    (cutoff_epoch,),
                )
                for row in _iter_rows(fb_rows, limit):
                    merged_text = row["merged_text"]
                    if not isinstance(merged_text, str) or not merged_text.strip():
                        continue
                    exp_route = str(row["expected_route"] or "").strip()
                    mapped_action = _TRIAGE_FEEDBACK_TO_ACTION.get(exp_route, "")
                    stage_path = str(row["stage_path"] or "").strip()
                    conf_raw = row["decision_confidence"]
                    conf_val = float(conf_raw) if conf_raw is not None else None
                    _record_observation(
                        raw_text=merged_text,
                        epoch_ts=float(row["updated_at_epoch"]),
                        source="triage_feedback",
                        reasons=[f"triage_feedback:{exp_route}"] if exp_route else ["triage_feedback"],
                        stage_path=stage_path,
                        confidence=conf_val,
                        preferred_action=mapped_action,
                    )

        if "staff_cases" in tables:
            rows = conn.execute(
                f"""
                SELECT
                    case_id,
                    case_kind,
                    summary,
                    latest_message,
                    created_at_epoch,
                    updated_at_epoch
                FROM staff_cases AS sc
                WHERE (created_at_epoch >= ? OR updated_at_epoch >= ?)
                  AND status <> 'ignored'
                  AND {_not_ignored_case_sql(conn, tables, inbound_cols, 'sc.case_id')}
                ORDER BY COALESCE(updated_at_epoch, created_at_epoch) DESC, case_id DESC
                """,
                (cutoff_epoch, cutoff_epoch),
            )
            for row in _iter_rows(rows, limit):
                latest_msg = str(row["latest_message"] or "").strip()
                summary_txt = str(row["summary"] or "").strip()
                question_text = latest_msg or summary_txt
                if not question_text:
                    continue
                case_kind = str(row["case_kind"] or "staff_todo").strip()
                ts = (
                    float(row["updated_at_epoch"])
                    if row["updated_at_epoch"] is not None
                    else float(row["created_at_epoch"])
                )
                _record_observation(
                    raw_text=question_text,
                    epoch_ts=ts,
                    source="staff_cases",
                    reasons=[f"staff_case:{case_kind}"],
                )

        if "preset_drafts" in tables:
            conn.create_function(
                "eval_export_strip",
                1,
                lambda value: str(value or "").strip(),
                deterministic=True,
            )
            draft_cols = _table_columns(conn, "preset_drafts")
            draft_filters: list[str] = []
            if "source_case_id" in draft_cols:
                draft_filters.append(
                    _not_ignored_case_sql(conn, tables, inbound_cols, "pd.source_case_id")
                )
            if {"source_event_seq"} <= draft_cols and {"seq", "ignored_at_epoch"} <= inbound_cols:
                draft_filters.append(
                    f"NOT ({_is_ignored_event_sql(inbound_cols, 'pd.source_event_seq')})"
                )
            if "merge_batches" in tables and {"batch_id", "merged_text"} <= _table_columns(
                conn, "merge_batches"
            ):
                draft_filters.append(
                    "NOT EXISTS (SELECT 1 FROM merge_batches AS ignored_mb "
                    "WHERE eval_export_strip(ignored_mb.merged_text) = "
                    "eval_export_strip(pd.source_question) "
                    f"AND {_is_ignored_batch_sql(conn, tables, inbound_cols, 'ignored_mb.batch_id')})"
                )
            draft_where = "".join(f"\n                  AND {clause}" for clause in draft_filters)
            rows = conn.execute(
                f"""
                SELECT pd.*
                FROM preset_drafts AS pd
                WHERE (pd.created_at_epoch >= ? OR pd.updated_at_epoch >= ?){draft_where}
                ORDER BY COALESCE(pd.updated_at_epoch, pd.created_at_epoch) DESC, pd.draft_id DESC
                """,
                (cutoff_epoch, cutoff_epoch),
            )
            for row in _iter_rows(rows, limit):
                draft = dict(row)
                src_q = str(draft["source_question"] or "").strip()
                if not src_q:
                    continue
                ts = (
                    float(row["updated_at_epoch"])
                    if row["updated_at_epoch"] is not None
                    else float(row["created_at_epoch"])
                )
                _record_observation(
                    raw_text=src_q,
                    epoch_ts=ts,
                    source="preset_drafts",
                    reasons=["preset_draft"],
                )

    ordered = sorted(
        accumulators.values(),
        key=lambda acc: (-acc.latest_epoch, -acc.occurrence_count, acc.candidate_id),
    )
    selected_records = [acc.to_record() for acc in ordered[: int(limit)]]

    fmt = "csv" if out_file.suffix.lower() == ".csv" else "jsonl"
    serialized = (
        _format_records_csv(selected_records)
        if fmt == "csv"
        else _format_records_jsonl(selected_records)
    )
    atomic_write_text(out_file, serialized, mode=0o600)

    source_breakdown: dict[str, int] = {
        "triage_runs": 0,
        "triage_feedback": 0,
        "staff_cases": 0,
        "preset_drafts": 0,
    }
    redacted_count = 0
    for rec in selected_records:
        if rec["redaction_tags"]:
            redacted_count += 1
        for src in rec["sources"]:
            source_breakdown[src] = source_breakdown.get(src, 0) + 1

    return {
        "db_path": str(db_file),
        "out_path": str(out_file),
        "format": fmt,
        "days": int(days),
        "exported_count": len(selected_records),
        "redacted_count": redacted_count,
        "deduped_skipped": deduped_skipped,
        "source_breakdown": source_breakdown,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m support_backend export-eval-candidates",
        description="Export redacted, deduplicated evaluation candidates from SQLite (read-only).",
    )
    parser.add_argument(
        "--db",
        default="/var/lib/private/wechat-relay/library-support.db",
        help="Path to SQLite database (opened read-only via ?mode=ro)",
    )
    parser.add_argument(
        "--out",
        default="/tmp/eval-candidates.jsonl",
        help="Output path (.jsonl or .csv, written atomically with mode 0600)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Lookback window in days (default: 7)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum deduplicated candidates to export (default: 100)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=0.75,
        help="Include triage_runs with decision_confidence below this threshold (0–1, default: 0.75)",
    )
    args = parser.parse_args(argv)
    try:
        summary = export_eval_candidates(
            db_path=Path(args.db),
            out_path=Path(args.out),
            days=args.days,
            limit=args.limit,
            min_confidence_threshold=args.min_confidence,
        )
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
