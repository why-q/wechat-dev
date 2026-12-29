"""Learned rules operations for the SQLite support store."""

from __future__ import annotations

from collections.abc import Mapping
import json
import sqlite3
from typing import Any
from .learned_rules import (
    DEFAULT_LEARN_AUTO_MIN_READERS,
    LearnedRule,
    MAX_STORED_READER_HASHES,
    VALID_LEARNED_MATCH_TYPES,
    VALID_LEARNED_STATUSES,
    VALID_LEARNED_TARGET_KINDS,
    normalize_learned_pattern,
    validate_exact_candidate,
    validate_regex_pattern,
)
from .schema import utc_iso as _utc_iso
from .db_common import _validate_learned_rule_privacy


class LearnedRouting:
    # ------------------------------------------------------------------
    # Feedback-enhancement learned routing rules
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_learned_rule(row: sqlite3.Row) -> LearnedRule:
        return LearnedRule(
            rule_id=int(row["rule_id"]),
            target_kind=str(row["target_kind"] or ""),
            target_id=str(row["target_id"] or ""),
            match_type=str(row["match_type"] or "exact"),
            normalized_pattern=str(row["normalized_pattern"] or ""),
            raw_example=str(row["raw_example"] or ""),
            status=str(row["status"] or "candidate"),
            source=str(row["source"] or "captured"),
            min_confidence=float(row["min_confidence"]) if row["min_confidence"] is not None else None,
            max_confidence=float(row["max_confidence"]) if row["max_confidence"] is not None else None,
            capture_count=int(row["capture_count"] or 0),
            distinct_readers_count=int(row["distinct_readers_count"] or 0),
            hit_count=int(row["hit_count"] or 0),
            last_hit_at_epoch=(
                float(row["last_hit_at_epoch"]) if row["last_hit_at_epoch"] is not None else None
            ),
            created_at_epoch=float(row["created_at_epoch"] or 0.0),
            promoted_at_epoch=(
                float(row["promoted_at_epoch"]) if row["promoted_at_epoch"] is not None else None
            ),
            updated_by=str(row["updated_by"] or ""),
            revoke_reason=str(row["revoke_reason"] or ""),
        )

    def record_learned_rule_candidate(
        self,
        *,
        target_kind: str,
        target_id: str,
        normalized_pattern: str,
        raw_example: str,
        reader_hash: str,
        confidence: float | None,
        auto_eligible: bool,
        auto_min_readers: int = DEFAULT_LEARN_AUTO_MIN_READERS,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Upsert a learned exact-rule candidate, enforcing conflict denylist and quorum auto-promotion."""
        clean_kind = str(target_kind or "").strip().lower()
        clean_target = str(target_id or "").strip()
        clean_pattern = normalize_learned_pattern(normalized_pattern)
        clean_example = " ".join(str(raw_example or "").split()).strip()[:32]
        clean_hash = str(reader_hash or "").strip()[:32]
        if clean_kind not in VALID_LEARNED_TARGET_KINDS or not clean_target or not clean_pattern:
            return {"action": "ignored", "reason": "invalid_input", "promoted": False, "rule": None}
        if clean_kind == "onsite":
            ok, reason, example_pattern = validate_exact_candidate(
                raw_example or normalized_pattern, target_kind=clean_kind, target_id=clean_target
            )
            if not ok or example_pattern != clean_pattern:
                return {
                    "action": "ignored",
                    "reason": reason if not ok else "example_pattern_mismatch",
                    "promoted": False,
                    "rule": None,
                }
            auto_eligible = False

        quorum = max(1, int(auto_min_readers))
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        conf_val = float(confidence) if confidence is not None else None

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE normalized_pattern = ?",
                (clean_pattern,),
            ).fetchone()

            if existing is None:
                hashes = [clean_hash] if clean_hash else []
                eligible_hashes = hashes if auto_eligible else []
                distinct_cnt = len(hashes)
                should_promote = len(eligible_hashes) >= quorum
                status = "active" if should_promote else "candidate"
                source = "auto_promoted" if should_promote else "captured"
                promoted_epoch = now_val if should_promote else None
                promoted_utc = now_utc if should_promote else None
                updated_by = "system:auto" if should_promote else ""
                with self._conn:
                    cur = self._conn.execute(
                        """
                        INSERT INTO learned_routing_rules(
                            target_kind, target_id, match_type, normalized_pattern, raw_example,
                            status, source, min_confidence, max_confidence,
                            capture_count, distinct_readers_count, reader_hashes_json,
                            eligible_reader_hashes_json, hit_count, created_at_epoch, created_at_utc,
                            promoted_at_epoch, promoted_at_utc,
                            updated_at_epoch, updated_at_utc, updated_by
                        ) VALUES (?, ?, 'exact', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_kind,
                            clean_target,
                            clean_pattern,
                            clean_example,
                            status,
                            source,
                            conf_val,
                            conf_val,
                            distinct_cnt,
                            json.dumps(hashes, ensure_ascii=False),
                            json.dumps(eligible_hashes, ensure_ascii=False),
                            now_val,
                            now_utc,
                            promoted_epoch,
                            promoted_utc,
                            now_val,
                            now_utc,
                            updated_by,
                        ),
                    )
                    rule_id = int(cur.lastrowid)
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                return {
                    "action": "auto_promoted" if should_promote else "created_candidate",
                    "promoted": should_promote,
                    "rule": self._row_to_learned_rule(row) if row is not None else None,
                }

            rule_id = int(existing["rule_id"])
            cur_status = str(existing["status"] or "")
            if cur_status in ("denylisted", "revoked"):
                return {
                    "action": "blocked",
                    "reason": cur_status,
                    "promoted": False,
                    "rule": self._row_to_learned_rule(existing),
                }

            if (
                str(existing["target_kind"] or "") != clean_kind
                or str(existing["target_id"] or "") != clean_target
            ):
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'denylisted',
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = 'system:conflict',
                            revoke_reason = ?
                        WHERE rule_id = ?
                        """,
                        (
                            now_val,
                            now_utc,
                            f"target_conflict:{clean_kind}:{clean_target}",
                            rule_id,
                        ),
                    )
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                return {
                    "action": "conflict_denylisted",
                    "promoted": False,
                    "demoted": cur_status == "active",
                    "rule": self._row_to_learned_rule(row) if row is not None else None,
                }

            try:
                stored_hashes = json.loads(str(existing["reader_hashes_json"] or "[]"))
                if not isinstance(stored_hashes, list):
                    stored_hashes = []
            except ValueError:
                stored_hashes = []
            stored_hashes = list(dict.fromkeys(h for h in stored_hashes if isinstance(h, str) and h))
            del stored_hashes[MAX_STORED_READER_HASHES:]
            try:
                eligible_hashes = json.loads(str(existing["eligible_reader_hashes_json"] or "[]"))
                if not isinstance(eligible_hashes, list):
                    eligible_hashes = []
            except ValueError:
                eligible_hashes = []
            eligible_hashes = list(dict.fromkeys(
                h for h in eligible_hashes if isinstance(h, str) and h in stored_hashes
            ))
            if clean_hash and clean_hash not in stored_hashes:
                if len(stored_hashes) < MAX_STORED_READER_HASHES:
                    stored_hashes.append(clean_hash)
                elif auto_eligible and len(eligible_hashes) < MAX_STORED_READER_HASHES:
                    # Keep the shared privacy cap while retaining verifiable promotion evidence.
                    replace_hash = next(h for h in stored_hashes if h not in eligible_hashes)
                    stored_hashes[stored_hashes.index(replace_hash)] = clean_hash
            if auto_eligible and clean_hash in stored_hashes and clean_hash not in eligible_hashes:
                eligible_hashes.append(clean_hash)
            # Older captures can overcount readers whose hashes were not retained.
            distinct_cnt = len(stored_hashes)

            capture_cnt = int(existing["capture_count"] or 0) + 1
            old_min = float(existing["min_confidence"]) if existing["min_confidence"] is not None else None
            old_max = float(existing["max_confidence"]) if existing["max_confidence"] is not None else None
            new_min = conf_val if old_min is None else (min(old_min, conf_val) if conf_val is not None else old_min)
            new_max = conf_val if old_max is None else (max(old_max, conf_val) if conf_val is not None else old_max)

            should_promote = (
                cur_status == "candidate"
                and str(existing["match_type"] or "exact") == "exact"
                and bool(auto_eligible)
                and len(eligible_hashes) >= quorum
            )
            new_status = "active" if should_promote else cur_status
            new_source = "auto_promoted" if should_promote else str(existing["source"] or "captured")
            promoted_epoch = now_val if should_promote else existing["promoted_at_epoch"]
            promoted_utc = now_utc if should_promote else existing["promoted_at_utc"]
            updated_by = "system:auto" if should_promote else str(existing["updated_by"] or "")

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET status = ?,
                        source = ?,
                        min_confidence = ?,
                        max_confidence = ?,
                        capture_count = ?,
                        distinct_readers_count = ?,
                        reader_hashes_json = ?,
                        eligible_reader_hashes_json = ?,
                        promoted_at_epoch = ?,
                        promoted_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        updated_by = ?
                    WHERE rule_id = ?
                    """,
                    (
                        new_status,
                        new_source,
                        new_min,
                        new_max,
                        capture_cnt,
                        distinct_cnt,
                        json.dumps(stored_hashes, ensure_ascii=False),
                        json.dumps(eligible_hashes, ensure_ascii=False),
                        promoted_epoch,
                        promoted_utc,
                        now_val,
                        now_utc,
                        updated_by,
                        rule_id,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            return {
                "action": "auto_promoted" if should_promote else "updated_candidate",
                "promoted": should_promote,
                "rule": self._row_to_learned_rule(row) if row is not None else None,
            }

    def list_active_learned_rules(self) -> list[LearnedRule]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM learned_routing_rules
                WHERE status = 'active'
                ORDER BY CASE match_type WHEN 'exact' THEN 0 ELSE 1 END, rule_id ASC
                """
            ).fetchall()
            return [self._row_to_learned_rule(row) for row in rows]

    def list_learned_rules(
        self,
        *,
        status: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        limit: int = 200,
    ) -> list[LearnedRule]:
        bounded = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if status and status in VALID_LEARNED_STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if target_kind and target_kind in VALID_LEARNED_TARGET_KINDS:
            clauses.append("target_kind = ?")
            params.append(target_kind)
        if target_id and str(target_id).strip():
            clauses.append("target_id = ?")
            params.append(str(target_id).strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(bounded)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM learned_routing_rules
                {where_sql}
                ORDER BY
                    CASE status WHEN 'candidate' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                    updated_at_epoch DESC,
                    rule_id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [self._row_to_learned_rule(row) for row in rows]

    def get_learned_rule(self, rule_id: int) -> LearnedRule | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(row) if row is not None else None

    def approve_learned_rule(
        self,
        rule_id: int,
        *,
        operator_username: str = "",
        match_type: str | None = None,
        normalized_pattern: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        existing_preset_aliases: Mapping[str, str] | None = None,
        gray_enroll_keyword: str = "",
        filter_rule_catalog: Any = None,
        policy_catalog: Any = None,
        now_epoch: float | None = None,
    ) -> LearnedRule | None:
        """Approve a rule, optionally editing pattern/match_type or rebinding to another template."""
        clean_op = str(operator_username or "").strip()[:64]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            if row is None:
                return None
            eff_kind = str(target_kind or row["target_kind"] or "").strip().lower()
            eff_target_id = str(target_id or row["target_id"] or "").strip()
            if eff_kind not in VALID_LEARNED_TARGET_KINDS or not eff_target_id:
                raise ValueError(f"unsupported target: {eff_kind!r}:{eff_target_id!r}")
            eff_type = str(match_type or row["match_type"] or "exact").strip().lower()
            if eff_type not in VALID_LEARNED_MATCH_TYPES:
                raise ValueError(f"unsupported match_type: {eff_type!r}")
            raw_input = str(normalized_pattern or "")
            provided_pattern = raw_input.strip()
            old_pattern = str(row["normalized_pattern"] or "")
            eff_pattern = provided_pattern or old_pattern
            eff_raw_example = str(row["raw_example"] or "")
            if eff_kind == "onsite":
                if eff_type != "exact":
                    raise ValueError("onsite_requires_exact")
                if provided_pattern:
                    eff_raw_example = raw_input
                elif normalize_learned_pattern(eff_raw_example) != old_pattern:
                    eff_raw_example = old_pattern
                ok, reason, eff_pattern = validate_exact_candidate(
                    eff_raw_example,
                    target_kind=eff_kind,
                    target_id=eff_target_id,
                    existing_preset_aliases=existing_preset_aliases,
                    gray_enroll_keyword=gray_enroll_keyword,
                    filter_rule_catalog=filter_rule_catalog,
                    policy_catalog=policy_catalog,
                )
                if not ok:
                    raise ValueError(reason)
                eff_raw_example = " ".join(eff_raw_example.split())
            elif eff_type == "exact":
                eff_pattern = normalize_learned_pattern(eff_pattern)
                if not eff_pattern:
                    raise ValueError("empty exact pattern")
                if provided_pattern and (
                    eff_pattern != old_pattern or normalize_learned_pattern(eff_raw_example) != eff_pattern
                ):
                    eff_raw_example = " ".join(provided_pattern.split())
            else:
                ok, reason = validate_regex_pattern(eff_pattern, policy_catalog=policy_catalog)
                if not ok:
                    raise ValueError(f"invalid regex pattern: {reason}")
            _validate_learned_rule_privacy(eff_pattern, eff_raw_example, policy_catalog=policy_catalog)
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'active',
                            source = 'human_approved',
                            target_kind = ?,
                            target_id = ?,
                            match_type = ?,
                            normalized_pattern = ?,
                            raw_example = ?,
                            promoted_at_epoch = ?,
                            promoted_at_utc = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = ?,
                            revoke_reason = ''
                        WHERE rule_id = ?
                        """,
                        (
                            eff_kind,
                            eff_target_id,
                            eff_type,
                            eff_pattern,
                            eff_raw_example[:32],
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            clean_op or "admin",
                            int(rule_id),
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise ValueError("duplicate_pattern") from exc
            updated = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(updated) if updated is not None else None

    def create_manual_learned_rule(
        self,
        *,
        target_kind: str,
        target_id: str,
        match_type: str = "exact",
        pattern: str,
        operator_username: str = "",
        existing_preset_aliases: Mapping[str, str] | None = None,
        gray_enroll_keyword: str = "",
        filter_rule_catalog: Any = None,
        policy_catalog: Any = None,
        now_epoch: float | None = None,
    ) -> LearnedRule:
        """Manually add (or reactivate for same template) an active keyword or anchored regex rule."""
        clean_kind = str(target_kind or "").strip().lower()
        clean_target = str(target_id or "").strip()
        clean_type = str(match_type or "exact").strip().lower()
        clean_op = str(operator_username or "").strip()[:64]
        raw_pattern = str(pattern or "")
        raw_input = " ".join(raw_pattern.split()).strip()
        if clean_kind not in VALID_LEARNED_TARGET_KINDS or not clean_target:
            raise ValueError("invalid_target")
        if clean_type not in VALID_LEARNED_MATCH_TYPES:
            raise ValueError("invalid_match_type")
        if clean_kind == "onsite":
            if clean_type != "exact":
                raise ValueError("onsite_requires_exact")
            ok, reason, eff_pattern = validate_exact_candidate(
                raw_pattern,
                target_kind=clean_kind,
                target_id=clean_target,
                existing_preset_aliases=existing_preset_aliases,
                gray_enroll_keyword=gray_enroll_keyword,
                filter_rule_catalog=filter_rule_catalog,
                policy_catalog=policy_catalog,
            )
            if not ok:
                raise ValueError(reason)
        elif clean_type == "exact":
            eff_pattern = normalize_learned_pattern(raw_input)
            if not eff_pattern or len(eff_pattern) > 24:
                raise ValueError("invalid_exact_pattern")
        else:
            eff_pattern = raw_input
            ok, reason = validate_regex_pattern(eff_pattern, policy_catalog=policy_catalog)
            if not ok:
                raise ValueError(f"invalid_regex:{reason}")
        _validate_learned_rule_privacy(eff_pattern, raw_input, policy_catalog=policy_catalog)

        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE normalized_pattern = ?",
                (eff_pattern,),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["target_kind"] or "") != clean_kind
                    or str(existing["target_id"] or "") != clean_target
                ):
                    raise ValueError("duplicate_pattern")
                rule_id = int(existing["rule_id"])
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'active',
                            source = 'human_approved',
                            match_type = ?,
                            raw_example = ?,
                            promoted_at_epoch = ?,
                            promoted_at_utc = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = ?,
                            revoke_reason = ''
                        WHERE rule_id = ?
                        """,
                        (
                            clean_type,
                            raw_input[:32],
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            clean_op or "admin",
                            rule_id,
                        ),
                    )
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_learned_rule(row)

            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO learned_routing_rules(
                        target_kind, target_id, match_type, normalized_pattern, raw_example,
                        status, source, capture_count, distinct_readers_count, reader_hashes_json,
                        hit_count, created_at_epoch, created_at_utc,
                        promoted_at_epoch, promoted_at_utc,
                        updated_at_epoch, updated_at_utc, updated_by
                    ) VALUES (?, ?, ?, ?, ?, 'active', 'human_approved', 0, 0, '[]', 0, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_kind,
                        clean_target,
                        clean_type,
                        eff_pattern,
                        raw_input[:32],
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                        clean_op or "admin",
                    ),
                )
                rule_id = int(cur.lastrowid)
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_learned_rule(row)

    def set_learned_rule_status(
        self,
        rule_id: int,
        *,
        status: str,
        operator_username: str = "",
        reason: str = "",
        now_epoch: float | None = None,
    ) -> LearnedRule | None:
        """Transition a learned rule to `revoked` or `denylisted`."""
        clean_status = str(status or "").strip().lower()
        if clean_status not in ("revoked", "denylisted"):
            raise ValueError(f"unsupported terminal status: {clean_status!r}")
        clean_op = str(operator_username or "").strip()[:64]
        clean_reason = str(reason or "").strip()[:200]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            if exists is None:
                return None
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET status = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        updated_by = ?,
                        revoke_reason = ?
                    WHERE rule_id = ?
                    """,
                    (clean_status, now_val, now_utc, clean_op or "admin", clean_reason, int(rule_id)),
                )
            updated = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(updated) if updated is not None else None

    def record_learned_rule_hit(
        self,
        rule_id: int,
        *,
        now_epoch: float | None = None,
    ) -> None:
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET hit_count = hit_count + 1,
                        last_hit_at_epoch = ?
                    WHERE rule_id = ?
                    """,
                    (now_val, int(rule_id)),
                )

    def learned_rules_summary(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt, COALESCE(SUM(hit_count), 0) AS hits
                FROM learned_routing_rules
                GROUP BY status
                """
            ).fetchall()
            counts = {"candidate": 0, "active": 0, "revoked": 0, "denylisted": 0, "total_hits": 0}
            for row in rows:
                st = str(row["status"] or "")
                if st in counts:
                    counts[st] = int(row["cnt"] or 0)
                counts["total_hits"] += int(row["hits"] or 0)
            return counts

    def get_builtin_template_overrides(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT template_id, body FROM builtin_template_overrides"
            ).fetchall()
            return {
                str(row["template_id"]): str(row["body"])
                for row in rows
                if str(row["template_id"] or "").strip() and str(row["body"] or "").strip()
            }

    def set_builtin_template_override(
        self,
        template_id: str,
        body: str,
        *,
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> str:
        clean_id = str(template_id or "").strip().lower()
        if clean_id not in ("greeting", "vague_complaint", "unknown"):
            raise ValueError(f"unsupported builtin template_id: {clean_id!r}")
        clean_body = str(body or "").replace("\r\n", "\n").strip()
        if not clean_body:
            raise ValueError("empty template body")
        if len(clean_body.encode("utf-8")) > 1800:
            raise ValueError("template body exceeds 1800 UTF-8 bytes")
        clean_op = str(operator_username or "").strip()[:64]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO builtin_template_overrides(
                        template_id, body, updated_at_epoch, updated_at_utc, updated_by
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(template_id) DO UPDATE SET
                        body = excluded.body,
                        updated_at_epoch = excluded.updated_at_epoch,
                        updated_at_utc = excluded.updated_at_utc,
                        updated_by = excluded.updated_by
                    """,
                    (clean_id, clean_body, now_val, now_utc, clean_op or "admin"),
                )
        return clean_body

    def reset_builtin_template_override(self, template_id: str) -> bool:
        clean_id = str(template_id or "").strip().lower()
        if clean_id not in ("greeting", "vague_complaint", "unknown"):
            raise ValueError(f"unsupported builtin template_id: {clean_id!r}")
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM builtin_template_overrides WHERE template_id = ?",
                    (clean_id,),
                )
                return int(cur.rowcount or 0) > 0
