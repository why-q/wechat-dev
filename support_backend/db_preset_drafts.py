"""Preset drafts operations for the SQLite support store."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Iterable, Sequence
from .presets import normalize_alias_text
from .schema import utc_iso as _utc_iso
from .db_common import _PRESET_DRAFT_DEDUPE_STATUSES


class PresetDrafts:
    # ------------------------------------------------------------------
    # Preset Drafts CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_string_sequence(items: Sequence[str] | Iterable[str], *, deduplicate: bool = False) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, str):
                continue
            val = item.strip()
            if not val:
                continue
            if deduplicate:
                if val in seen:
                    continue
                seen.add(val)
            cleaned.append(val)
        return cleaned

    def _row_to_preset_draft(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "draft_id": int(row["draft_id"]),
            "source_case_id": int(row["source_case_id"]) if row["source_case_id"] is not None else None,
            "source_event_seq": int(row["source_event_seq"]) if row["source_event_seq"] is not None else None,
            "source_question": str(row["source_question"]),
            "staff_reply": str(row["staff_reply"]),
            "mode": str(row["mode"]),
            "target_preset_id": str(row["target_preset_id"]),
            "preset_id": str(row["preset_id"]),
            "title": str(row["title"]),
            "aliases": self._parse_json_str_list(row["aliases_json"]),
            "applicability": str(row["applicability"]),
            "body": str(row["body"]),
            "revision_note": str(row["revision_note"]),
            "ai_generation_note": str(row["ai_generation_note"]),
            "ai_review_status": str(row["ai_review_status"]),
            "ai_review_reasons": self._parse_json_str_list(row["ai_review_reasons_json"]),
            "ai_review_suggestion": str(row["ai_review_suggestion"]),
            "status": str(row["status"]),
            "created_by": str(row["created_by"]),
            "reviewed_by": str(row["reviewed_by"]),
            "created_at_epoch": float(row["created_at_epoch"]),
            "created_at_utc": str(row["created_at_utc"]),
            "updated_at_epoch": float(row["updated_at_epoch"]),
            "updated_at_utc": str(row["updated_at_utc"]),
            "published_at_utc": row["published_at_utc"],
        }

    def create_preset_draft(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question: str = "",
        staff_reply: str = "",
        mode: str = "create",
        target_preset_id: str = "",
        preset_id: str = "",
        title: str = "",
        aliases: Sequence[str] = (),
        applicability: str = "",
        body: str = "",
        revision_note: str = "",
        ai_generation_note: str = "",
        created_by: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Persist a newly generated `1.` preset template draft."""
        clean_mode = mode.strip() if isinstance(mode, str) else "create"
        if clean_mode not in ("create", "merge"):
            raise ValueError(f"invalid draft mode: {mode!r}")
        aliases_list = self._clean_string_sequence(aliases, deduplicate=True)
        aliases_json = json.dumps(aliases_list, ensure_ascii=False, separators=(",", ":"))
        clean_revision_note = (
            revision_note.replace("\r\n", "\n").replace("\r", "\n").strip()
            if isinstance(revision_note, str)
            else ""
        )

        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO preset_drafts(
                        source_case_id, source_event_seq, source_question, staff_reply,
                        mode, target_preset_id, preset_id, title, aliases_json,
                        applicability, body, revision_note, ai_generation_note,
                        ai_review_status, ai_review_reasons_json, ai_review_suggestion,
                        status, created_by, reviewed_by,
                        created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '[]', '', 'draft', ?, '', ?, ?, ?, ?)
                    """,
                    (
                        source_case_id,
                        source_event_seq,
                        source_question.strip(),
                        staff_reply.strip(),
                        clean_mode,
                        target_preset_id.strip(),
                        preset_id.strip(),
                        title.strip(),
                        aliases_json,
                        applicability.strip(),
                        body.strip(),
                        clean_revision_note,
                        ai_generation_note.strip(),
                        created_by.strip(),
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                    ),
                )
                draft_id = int(cursor.lastrowid)
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_preset_draft(row)

    def _has_preset_draft_locked(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
    ) -> bool:
        clean_statuses = tuple(s.strip() for s in statuses if isinstance(s, str) and s.strip())
        if not clean_statuses:
            return False
        placeholders = ", ".join("?" for _ in clean_statuses)
        if source_case_id is not None:
            row = self._conn.execute(
                f"SELECT 1 FROM preset_drafts WHERE status IN ({placeholders}) AND source_case_id = ? LIMIT 1",
                (*clean_statuses, int(source_case_id)),
            ).fetchone()
            if row is not None:
                return True
        if source_event_seq is not None:
            row = self._conn.execute(
                f"SELECT 1 FROM preset_drafts WHERE status IN ({placeholders}) AND source_event_seq = ? LIMIT 1",
                (*clean_statuses, int(source_event_seq)),
            ).fetchone()
            if row is not None:
                return True
        clean_q_key = normalize_alias_text(source_question_key) if source_question_key else ""
        if clean_q_key:
            cursor = self._conn.execute(
                f"SELECT source_question FROM preset_drafts WHERE status IN ({placeholders}) AND source_question <> ''",
                clean_statuses,
            )
            try:
                for row in cursor:
                    if normalize_alias_text(str(row["source_question"] or "")) == clean_q_key:
                        return True
            finally:
                cursor.close()
        return False

    def has_preset_draft(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
    ) -> bool:
        """Return True if any preset draft in ``statuses`` matches case, event, or normalized question."""
        with self._lock:
            return self._has_preset_draft_locked(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question_key=source_question_key,
                statuses=statuses,
            )

    def create_preset_draft_if_absent(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        dedupe_statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
        source_question: str = "",
        staff_reply: str = "",
        mode: str = "create",
        target_preset_id: str = "",
        preset_id: str = "",
        title: str = "",
        aliases: Sequence[str] = (),
        applicability: str = "",
        body: str = "",
        revision_note: str = "",
        ai_generation_note: str = "",
        created_by: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically verify no matching draft exists across ``dedupe_statuses``, then insert."""
        with self._lock:
            if self._has_preset_draft_locked(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question_key=source_question_key,
                statuses=dedupe_statuses,
            ):
                return None
            return self.create_preset_draft(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question=source_question,
                staff_reply=staff_reply,
                mode=mode,
                target_preset_id=target_preset_id,
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                revision_note=revision_note,
                ai_generation_note=ai_generation_note,
                created_by=created_by,
                now_epoch=now_epoch,
            )

    def get_preset_draft(self, draft_id: int) -> dict[str, Any] | None:
        """Fetch one preset draft by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def list_preset_drafts(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List preset drafts ordered by most recently updated."""
        bounded = max(1, min(limit, 200))
        where_sql = "WHERE status = ?" if status else ""
        params: tuple[Any, ...] = (status, bounded) if status else (bounded,)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM preset_drafts
                {where_sql}
                ORDER BY updated_at_epoch DESC, draft_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_preset_draft(row) for row in rows]

    def count_preset_drafts_by_status(self) -> dict[str, int]:
        """Return total preset draft counts per status (`draft`, `published`, `rejected`)."""
        counts: dict[str, int] = {"draft": 0, "published": 0, "rejected": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM preset_drafts GROUP BY status"
            ).fetchall()
        for row in rows:
            st = str(row["status"] or "")
            if st:
                counts[st] = int(row["cnt"] or 0)
        return counts

    def update_preset_draft(
        self,
        draft_id: int,
        *,
        mode: str | None = None,
        target_preset_id: str | None = None,
        preset_id: str | None = None,
        title: str | None = None,
        aliases: Sequence[str] | None = None,
        applicability: str | None = None,
        body: str | None = None,
        revision_note: str | None = None,
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Edit preset draft fields and reset ai_review_status to 'pending' whenever content changes."""
        if mode is not None:
            clean_mode = mode.strip() if isinstance(mode, str) else ""
            if clean_mode not in ("create", "merge"):
                raise ValueError(f"invalid draft mode: {mode!r}")
        else:
            clean_mode = None

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None

            new_mode = clean_mode if clean_mode is not None else str(existing["mode"])
            new_target = (
                target_preset_id.strip() if target_preset_id is not None else str(existing["target_preset_id"])
            )
            new_preset_id = preset_id.strip() if preset_id is not None else str(existing["preset_id"])
            new_title = title.strip() if title is not None else str(existing["title"])
            if aliases is not None:
                new_aliases_list = self._clean_string_sequence(aliases, deduplicate=True)
                new_aliases_json = json.dumps(new_aliases_list, ensure_ascii=False, separators=(",", ":"))
            else:
                new_aliases_json = str(existing["aliases_json"])
            new_applicability = (
                applicability.strip() if applicability is not None else str(existing["applicability"])
            )
            new_body = body.strip() if body is not None else str(existing["body"])
            new_revision_note = (
                revision_note.replace("\r\n", "\n").replace("\r", "\n").strip()
                if revision_note is not None
                else str(existing["revision_note"])
            )

            content_changed = (
                new_mode != str(existing["mode"])
                or new_target != str(existing["target_preset_id"])
                or new_preset_id != str(existing["preset_id"])
                or new_title != str(existing["title"])
                or new_aliases_json != str(existing["aliases_json"])
                or new_applicability != str(existing["applicability"])
                or new_body != str(existing["body"])
                or new_revision_note != str(existing["revision_note"])
            )
            new_review_status = "pending" if content_changed else str(existing["ai_review_status"])
            new_review_reasons = "[]" if content_changed else str(existing["ai_review_reasons_json"])
            new_review_suggestion = "" if content_changed else str(existing["ai_review_suggestion"])

            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [
                new_mode,
                new_target,
                new_preset_id,
                new_title,
                new_aliases_json,
                new_applicability,
                new_body,
                new_revision_note,
                new_review_status,
                new_review_reasons,
                new_review_suggestion,
                now_val,
                now_utc,
                int(draft_id),
            ]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET mode = ?,
                        target_preset_id = ?,
                        preset_id = ?,
                        title = ?,
                        aliases_json = ?,
                        applicability = ?,
                        body = ?,
                        revision_note = ?,
                        ai_review_status = ?,
                        ai_review_reasons_json = ?,
                        ai_review_suggestion = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def set_preset_draft_review(
        self,
        draft_id: int,
        *,
        ai_review_status: str,
        reasons: Sequence[str],
        suggestion: str,
        reviewed_by: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Persist deterministic/AI review outcome on a preset draft."""
        clean_status = ai_review_status.strip() if isinstance(ai_review_status, str) else ""
        if not clean_status:
            raise ValueError("ai_review_status must be non-empty")
        reasons_json = json.dumps(
            self._clean_string_sequence(reasons), ensure_ascii=False, separators=(",", ":")
        )
        clean_suggestion = suggestion.strip() if isinstance(suggestion, str) else ""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [
                clean_status,
                reasons_json,
                clean_suggestion,
                final_reviewer,
                now_val,
                now_utc,
                int(draft_id),
            ]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET ai_review_status = ?,
                        ai_review_reasons_json = ?,
                        ai_review_suggestion = ?,
                        reviewed_by = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def mark_preset_draft_published(
        self,
        draft_id: int,
        *,
        reviewed_by: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark a preset draft as published and record published_at_utc."""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [final_reviewer, now_utc, now_val, now_utc, int(draft_id)]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET status = 'published',
                        reviewed_by = ?,
                        published_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def reject_preset_draft(
        self,
        draft_id: int,
        *,
        reviewed_by: str = "",
        reason: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark a preset draft as rejected and optionally append a rejection reason."""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, ai_review_reasons_json, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            reasons = self._parse_json_str_list(existing["ai_review_reasons_json"])
            if clean_reason and clean_reason not in reasons:
                reasons.append(clean_reason)
            reasons_json = json.dumps(reasons, ensure_ascii=False, separators=(",", ":"))
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [final_reviewer, reasons_json, now_val, now_utc, int(draft_id)]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET status = 'rejected',
                        reviewed_by = ?,
                        ai_review_reasons_json = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None
