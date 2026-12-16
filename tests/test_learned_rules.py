"""Unit tests for feedback-enhancement learned routing rules and store methods."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.learned_rules import (
    LearnedRule,
    LearnedRuleMatcher,
    build_target_template_registry,
    hash_reader_for_quorum,
    normalize_learned_pattern,
    parse_target_key,
    validate_exact_candidate,
    validate_regex_pattern,
)


class LearnedRulesTests(unittest.TestCase):
    def test_normalize_and_validate_exact_candidate(self) -> None:
        assert normalize_learned_pattern("  早上好！！[微笑] ") == "早上好"
        assert normalize_learned_pattern("Hi!!!") == "hi"

        ok, reason, norm = validate_exact_candidate(
            "早上好呀！",
            target_kind="greeting",
            target_id="greeting",
        )
        assert ok is True
        assert reason == "ok"
        assert norm == "早上好呀"

        # Blocks PII / digits / URL / book title / personal phrasing / safety / incident.
        for bad, expected in [
            ("我学号20241234几点开门", "contains_long_digits"),
            ("请看 https://lib.stu.edu.cn", "contains_url"),
            ("我想找《火灾逃生手册》", "contains_book_title"),
            ("图书馆着火了怎么办", "safety_keyword_blocked"),
            ("图书续借报错了", "incident_or_error_blocked"),
            ("好", "too_short"),
            ("请问明天东海岸图书馆一楼二楼三楼四楼到底几点开门关门呀", "too_long"),
            ("你好", "already_in_static_greetings"),
            ("谢谢", "already_in_static_invalids"),
        ]:
            ok2, reason2, _ = validate_exact_candidate(bad, target_kind="preset", target_id="preset_opening_hours")
            assert ok2 is False, f"expected {bad!r} to be rejected"
            assert reason2 == expected

        # vague_complaint allows generic complaints while still blocking safety/personal terms.
        ok_vc, _, norm_vc = validate_exact_candidate(
            "系统太差了",
            target_kind="vague_complaint",
            target_id="vague_complaint",
        )
        assert ok_vc is True
        assert norm_vc == "系统太差了"

        ok_vc_bad, reason_vc, _ = validate_exact_candidate(
            "我被锁在图书馆了",
            target_kind="vague_complaint",
            target_id="vague_complaint",
        )
        assert ok_vc_bad is False
        assert reason_vc == "safety_keyword_blocked"

        # Conflict with existing preset alias.
        ok_dup, reason_dup, _ = validate_exact_candidate(
            "开馆时间",
            target_kind="preset",
            target_id="preset_opening_hours",
            existing_preset_aliases={"开馆时间": "preset_opening_hours"},
        )
        assert ok_dup is False
        assert reason_dup == "already_in_preset_aliases"

        ok_conf, reason_conf, _ = validate_exact_candidate(
            "开馆时间",
            target_kind="greeting",
            target_id="greeting",
            existing_preset_aliases={"开馆时间": "preset_opening_hours"},
        )
        assert ok_conf is False
        assert reason_conf == "conflicts_existing_preset_alias"

    def test_validate_regex_pattern(self) -> None:
        assert validate_regex_pattern(r"^(?:早上|中午|晚上)好[呀啊吗]?$") == (True, "ok")
        assert validate_regex_pattern("早上好")[0] is False  # not anchored
        assert validate_regex_pattern("^早上好.*$")[0] is False  # unguarded .*
        assert validate_regex_pattern("^(a+)+$")[0] is False  # nested quantifier
        assert validate_regex_pattern("^[unclosed$")[0] is False  # invalid regex

    def test_onsite_target_catalog_and_guardrails(self) -> None:
        template = next(
            t for t in build_target_template_registry(None, builtin_overrides={"onsite": "自定义回复"})
            if t.target_key == "onsite:onsite"
        )
        assert template.title == "现场处置"
        assert template.is_builtin and not template.editable and not template.is_overridden
        assert "补充校区" in template.reply_preview
        assert parse_target_key(template.target_key) == ("onsite", "onsite")
        with self.assertRaises(ValueError):
            parse_target_key("onsite:east_coast")

        for phrase, expected in (
            ("图书馆好热！", (True, "ok", "图书馆好热")),
            ("图书馆着火了", (False, "safety_keyword_blocked", "")),
            ("图书馆着[微笑]火了", (False, "safety_keyword_blocked", "")),
            ("图书馆好热打１１９", (False, "safety_keyword_blocked", "")),
            ("我学号是壹贰叁", (False, "personal_or_case_specific", "")),
            ("东海岸桑浦山都热", (False, "onsite_location_blocked", "")),
            ("三楼好热", (False, "onsite_location_blocked", "")),
        ):
            with self.subTest(phrase=phrase):
                assert validate_exact_candidate(phrase, target_kind="onsite", target_id="onsite") == expected

    def test_onsite_capture_never_promotes_and_approval_matches_exact_phrase(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, SupportStore(Path(tmpdir) / "support.db") as store:
            capture = {
                "target_kind": "onsite",
                "target_id": "onsite",
                "normalized_pattern": "图书馆好热",
                "raw_example": "图书馆好热！",
                "confidence": 0.99,
                "auto_eligible": True,
                "auto_min_readers": 1,
            }
            for overrides in (
                {"target_id": "east_coast"},
                {"raw_example": "图书馆好热[我学号是壹贰叁]"},
                {"raw_example": "馆里好热"},
            ):
                result = store.record_learned_rule_candidate(**(capture | overrides), reader_hash="a")
                assert result["action"] == "ignored"

            for reader in ("a", "b", "c"):
                result = store.record_learned_rule_candidate(**capture, reader_hash=reader)
                assert result["promoted"] is False
                assert result["rule"].status == "candidate"
            candidate = result["rule"]
            assert candidate.distinct_readers_count == 3
            assert LearnedRuleMatcher(store.list_active_learned_rules()).match_tier1("图书馆好热") == (None, "")

            for edit in (
                {"target_id": "east_coast"},
                {"match_type": "regex", "normalized_pattern": "^图书馆好热$"},
                {"normalized_pattern": "东海岸太热"},
                {"normalized_pattern": "图书馆着火了"},
            ):
                with self.assertRaises(ValueError):
                    store.approve_learned_rule(candidate.rule_id, operator_username="reviewer", **edit)
            approved = store.approve_learned_rule(candidate.rule_id, operator_username="reviewer")
            assert approved.source == "human_approved" and approved.status == "active"
            matcher = LearnedRuleMatcher(store.list_active_learned_rules())
            assert matcher.match_tier1("图书馆好热？！") == (approved, "learned_exact")
            assert matcher.match_tier1("今天图书馆好热") == (None, "")

    def test_onsite_manual_creation_validates_target_kind_and_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, SupportStore(Path(tmpdir) / "support.db") as store:
            create = {"target_kind": "onsite", "target_id": "onsite", "operator_username": "reviewer"}
            for overrides in (
                {"target_id": "sangpushan", "pattern": "馆里好冷"},
                {"match_type": "regex", "pattern": "^馆里好冷$"},
                {"pattern": "馆里好冷\n真冷"},
                {"pattern": "馆里好冷ａｂ＠ｘ．ｃｏｍ"},
            ):
                with self.assertRaises(ValueError):
                    store.create_manual_learned_rule(**(create | overrides))
            rule = store.create_manual_learned_rule(**create, pattern="馆里好冷！")
            assert rule.source == "human_approved" and rule.updated_by == "reviewer"
            matcher = LearnedRuleMatcher(store.list_active_learned_rules())
            assert matcher.match_tier1("馆里好冷") == (rule, "learned_exact")

    def test_manual_rule_creation_blocks_identity_values_but_preserves_public_terms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, SupportStore(Path(tmpdir) / "support.db") as store:
            target = {"target_kind": "preset", "target_id": "preset_opening_hours"}
            for match_type, pattern in (
                ("exact", "学号２０２４１２３４"),
                ("exact", "借阅证号：壹贰叁肆"),
                ("exact", "学号AB12CD34"),
                ("exact", "138-0013-8000"),
                ("exact", "p＠example．test"),
                ("exact", "oabcdefghijklmnopqrstuv"),
                ("regex", r"^p@example\.test$"),
            ):
                with self.subTest(match_type=match_type, pattern=pattern):
                    with self.assertRaisesRegex(ValueError, "^private_pattern$"):
                        store.create_manual_learned_rule(**target, match_type=match_type, pattern=pattern)
            assert store.list_learned_rules() == []

            for phrase in ("学号", "一卡通", "续", "0754-86500000", "o_refslib@stu.edu.cn"):
                rule = store.create_manual_learned_rule(**target, pattern=phrase)
                matcher = LearnedRuleMatcher(store.list_active_learned_rules())
                assert matcher.match_tier1(phrase) == (rule, "learned_exact")

    def test_manual_approval_blocks_identity_without_changing_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, SupportStore(Path(tmpdir) / "support.db") as store:
            candidate = store.record_learned_rule_candidate(
                target_kind="invalid", target_id="invalid", normalized_pattern="无需回复",
                raw_example="无需回复！", reader_hash="sample", confidence=0.75, auto_eligible=False,
            )["rule"]
            for match_type, pattern in (("exact", "学号20241234"), ("regex", r"^p@example\.test$")):
                with self.subTest(match_type=match_type):
                    with self.assertRaisesRegex(ValueError, "^private_pattern$"):
                        store.approve_learned_rule(candidate.rule_id, match_type=match_type, normalized_pattern=pattern)
                    assert store.get_learned_rule(candidate.rule_id) == candidate
                    assert store.list_active_learned_rules() == []

            legacy = store.record_learned_rule_candidate(
                target_kind="invalid", target_id="invalid", normalized_pattern="无需答复",
                raw_example="无需答复，学号20241234", reader_hash="sample", confidence=0.75, auto_eligible=False,
            )["rule"]
            with self.assertRaisesRegex(ValueError, "^private_pattern$"):
                store.approve_learned_rule(legacy.rule_id)
            assert store.get_learned_rule(legacy.rule_id) == legacy
            approved = store.approve_learned_rule(legacy.rule_id, normalized_pattern="无需答复")
            assert approved.status == "active" and approved.raw_example == "无需答复"

    def test_store_quorum_auto_promotion_conflict_and_feedback_auto_revoke(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db")
        try:
            h1 = hash_reader_for_quorum("acc1", "reader_a")
            h2 = hash_reader_for_quorum("acc1", "reader_b")
            assert h1 != h2
            assert "reader_a" not in h1

            # Low confidence -> stays candidate even with 2 distinct readers.
            r1 = store.record_learned_rule_candidate(
                target_kind="greeting",
                target_id="greeting",
                normalized_pattern="早上好呀",
                raw_example="早上好呀",
                reader_hash=h1,
                confidence=0.78,
                auto_eligible=False,
            )
            assert r1["action"] == "created_candidate"
            assert r1["promoted"] is False
            assert r1["rule"].status == "candidate"

            r2 = store.record_learned_rule_candidate(
                target_kind="greeting",
                target_id="greeting",
                normalized_pattern="早上好呀",
                raw_example="早上好呀",
                reader_hash=h2,
                confidence=0.80,
                auto_eligible=False,
            )
            assert r2["promoted"] is False
            assert r2["rule"].status == "candidate"
            assert r2["rule"].distinct_readers_count == 2

            # High confidence from 1 reader -> candidate; same reader again -> still candidate; 2nd reader -> auto_promoted!
            p1 = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="几点开馆",
                raw_example="几点开馆？",
                reader_hash=h1,
                confidence=0.95,
                auto_eligible=True,
            )
            assert p1["promoted"] is False
            assert p1["rule"].status == "candidate"

            p1_dup = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="几点开馆",
                raw_example="几点开馆",
                reader_hash=h1,
                confidence=0.96,
                auto_eligible=True,
            )
            assert p1_dup["promoted"] is False
            assert p1_dup["rule"].distinct_readers_count == 1
            assert p1_dup["rule"].capture_count == 2

            p2 = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="几点开馆",
                raw_example="几点开馆",
                reader_hash=h2,
                confidence=0.94,
                auto_eligible=True,
            )
            assert p2["action"] == "auto_promoted"
            assert p2["promoted"] is True
            assert p2["rule"].status == "active"
            assert p2["rule"].source == "auto_promoted"
            assert p2["rule"].distinct_readers_count == 2
            rule_id = p2["rule"].rule_id

            # Matcher picks up active exact rule.
            matcher = LearnedRuleMatcher(store.list_active_learned_rules())
            hit_rule, match_stage = matcher.match_tier1("几点开馆？！")
            assert hit_rule is not None
            assert hit_rule.rule_id == rule_id
            assert match_stage == "learned_exact"

            # Record a triage run referencing rule_id, then mark misrouted -> auto-revokes rule!
            ingest = store.ingest_event(
                {
                    "to_user": "acc1",
                    "from_user": "reader_c",
                    "msg_id": "m-learned-1",
                    "msg_type": "text",
                    "content": "几点开馆",
                },
                classify_message("text", "几点开馆"),
            )
            assert ingest.batch is not None
            run_id = store.record_triage_run(
                batch_id=ingest.batch.batch_id,
                account_id="acc1",
                reader_id="reader_c",
                generation=1,
                clarified_already=False,
                stage_path="learned_exact",
                preset_id="preset_opening_hours",
                learned_rule_id=rule_id,
            )
            # Marking "ok" does NOT revoke.
            fb_ok = store.upsert_triage_feedback(run_id=run_id, expected_route="ok", operator_username="admin")
            assert fb_ok is not None
            assert fb_ok["revoked_rule_id"] is None
            assert store.get_learned_rule(rule_id).status == "active"

            # Marking misrouted DOES auto-revoke.
            fb_bad = store.upsert_triage_feedback(
                run_id=run_id,
                expected_route="tier2_rag",
                operator_username="admin",
            )
            assert fb_bad is not None
            assert fb_bad["revoked_rule_id"] == rule_id
            revoked = store.get_learned_rule(rule_id)
            assert revoked is not None
            assert revoked.status == "revoked"
            assert "triage_feedback:tier2_rag" in revoked.revoke_reason

            # Cross-target conflict -> immediately denylisted.
            c1 = store.record_learned_rule_candidate(
                target_kind="greeting",
                target_id="greeting",
                normalized_pattern="图书馆你好",
                raw_example="图书馆你好",
                reader_hash=h1,
                confidence=0.95,
                auto_eligible=True,
            )
            assert c1["rule"].status == "candidate"
            c2 = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="图书馆你好",
                raw_example="图书馆你好",
                reader_hash=h2,
                confidence=0.95,
                auto_eligible=True,
            )
            assert c2["action"] == "conflict_denylisted"
            assert c2["rule"].status == "denylisted"
        finally:
            store.close()

    def test_mixed_confidence_quorum_preserves_review_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, SupportStore(Path(tmp) / "support.db") as store:
            capture = dict(
                target_kind="preset", target_id="preset_opening_hours",
                normalized_pattern="几点开馆", raw_example="几点开馆", auto_min_readers=2,
            )
            for index, (reader, eligible) in enumerate(
                (("low", False), ("high", True), ("high", True), ("", True))
            ):
                result = store.record_learned_rule_candidate(
                    **capture, reader_hash=reader, confidence=0.95 if eligible else 0.70,
                    auto_eligible=eligible,
                )
                assert result["promoted"] is False
                assert result["rule"].status == "candidate"
                assert result["rule"].capture_count == index + 1
                assert result["rule"].distinct_readers_count == min(index + 1, 2)
            reviewed = store.list_learned_rules(status="candidate")[0].to_dict()
            assert reviewed["capture_count"] == 4
            assert reviewed["distinct_readers_count"] == 2
            result = store.record_learned_rule_candidate(
                **capture, reader_hash="low", confidence=0.95, auto_eligible=True,
            )
            assert result["promoted"] is True
            assert result["rule"].status == "active"
            assert result["rule"].capture_count == 5
            assert result["rule"].distinct_readers_count == 2

    def test_qualified_readers_can_promote_after_review_hash_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, SupportStore(Path(tmp) / "support.db") as store:
            capture = dict(
                target_kind="preset", target_id="preset_opening_hours",
                normalized_pattern="几点开馆", raw_example="几点开馆",
            )
            for i in range(10):
                store.record_learned_rule_candidate(
                    **capture, reader_hash=f"low{i}", confidence=0.70, auto_eligible=False,
                )
            for reader, expected in (("high1", False), ("high1", False), ("high2", True)):
                result = store.record_learned_rule_candidate(
                    **capture, reader_hash=reader, confidence=0.95, auto_eligible=True,
                )
                assert result["promoted"] is expected
                assert result["rule"].distinct_readers_count == 10

    def test_legacy_upgrade_and_backup_restore_require_new_qualified_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            capture = dict(
                target_kind="preset", target_id="preset_opening_hours",
                normalized_pattern="几点开馆", raw_example="几点开馆",
                confidence=0.95, auto_eligible=True, auto_min_readers=3,
            )
            with SupportStore(db_path) as store:
                for reader in ("old1", "old2"):
                    result = store.record_learned_rule_candidate(**capture, reader_hash=reader)
                rule_id = result["rule"].rule_id
            with closing(sqlite3.connect(db_path)) as conn, conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(learned_routing_rules)")}
                if "eligible_reader_hashes_json" in columns:
                    conn.execute("ALTER TABLE learned_routing_rules DROP COLUMN eligible_reader_hashes_json")
                conn.execute("UPDATE schema_meta SET value = '18' WHERE key = 'schema_version'")
            legacy_backup = Path(tmp) / "legacy-backup.db"
            with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(legacy_backup)) as dest:
                source.backup(dest)
            for path, restore_legacy in ((db_path, False), (Path(tmp) / "restored.db", True)):
                with self.subTest(restore_legacy=restore_legacy), SupportStore(path) as store:
                    if restore_legacy:
                        store.restore_from_sqlite(legacy_backup, include_config=True)
                    candidate = store.get_learned_rule(rule_id)
                    assert candidate.capture_count == 2
                    assert candidate.distinct_readers_count == 2
                    assert candidate.status == "candidate"
                    for reader in ("old1", "old2"):
                        result = store.record_learned_rule_candidate(**capture, reader_hash=reader)
                        assert result["promoted"] is False
                        assert result["rule"].distinct_readers_count == 2
                    backup = Path(tmp) / f"qualified-{restore_legacy}.db"
                    store.export_sqlite_backup(backup)
                    store.restore_from_sqlite(backup, include_config=True)
                    repeated = store.record_learned_rule_candidate(**capture, reader_hash="old1")
                    assert repeated["promoted"] is False
                    promoted = store.record_learned_rule_candidate(**capture, reader_hash="new3")
                    assert promoted["promoted"] is True
                    assert promoted["rule"].distinct_readers_count == 3
                    assert promoted["rule"].capture_count == 6

    def test_reader_hash_cap_preserves_quorum_and_capture_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "support.db"
            with SupportStore(db_path) as store:
                capture = dict(
                    target_kind="preset", target_id="preset_opening_hours",
                    normalized_pattern="几点开馆", raw_example="几点开馆",
                    confidence=0.95, auto_eligible=True, auto_min_readers=12,
                )
                hashes = [hash_reader_for_quorum("acc1", f"r{i}") for i in range(11)]
                for reader_hash in [*hashes, hashes[-1], hashes[-1]]:
                    result = store.record_learned_rule_candidate(**capture, reader_hash=reader_hash)
                    assert result["rule"].status == "candidate"

                candidate = result["rule"]
                assert candidate.capture_count == 13
                assert candidate.distinct_readers_count == 10
                with closing(sqlite3.connect(db_path)) as conn:
                    (stored_hashes,) = conn.execute(
                        "SELECT reader_hashes_json FROM learned_routing_rules WHERE rule_id = ?",
                        (candidate.rule_id,),
                    ).fetchone()
                assert json.loads(stored_hashes) == hashes[:10]

                promoted = store.record_learned_rule_candidate(
                    **(capture | {"auto_min_readers": 10}), reader_hash=hashes[0],
                )
                assert promoted["rule"].status == "active"
                assert promoted["rule"].distinct_readers_count == 10

    def test_inflated_reader_count_from_legacy_row_cannot_promote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "support.db"
            with SupportStore(db_path) as store:
                capture = dict(
                    target_kind="preset", target_id="preset_opening_hours",
                    normalized_pattern="几点开馆", raw_example="几点开馆",
                    confidence=0.95, auto_eligible=True, auto_min_readers=12,
                )
                for i in range(10):
                    result = store.record_learned_rule_candidate(**capture, reader_hash=f"h{i}")
                rule_id = result["rule"].rule_id
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    conn.execute(
                        "UPDATE learned_routing_rules SET distinct_readers_count = 12 WHERE rule_id = ?",
                        (rule_id,),
                    )

                result = store.record_learned_rule_candidate(**capture, reader_hash="h0")
                assert result["rule"].status == "candidate"
                assert store.get_learned_rule(rule_id).distinct_readers_count == 10

    def test_reader_threshold_one_requires_a_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, SupportStore(Path(tmp) / "support.db") as store:
            capture = dict(
                target_kind="preset", target_id="preset_opening_hours",
                normalized_pattern="几点开馆", raw_example="几点开馆",
                confidence=0.95, auto_eligible=True, auto_min_readers=1,
            )
            anonymous = store.record_learned_rule_candidate(**capture, reader_hash="")
            assert anonymous["rule"].status == "candidate"
            assert anonymous["rule"].distinct_readers_count == 0
            known = store.record_learned_rule_candidate(**capture, reader_hash="h1")
            assert known["rule"].status == "active"
            assert known["rule"].distinct_readers_count == 1

    def test_approve_regex_and_match_learned_rule(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db")
        try:
            h1 = hash_reader_for_quorum("acc1", "r1")

            r_greet = store.record_learned_rule_candidate(
                target_kind="greeting",
                target_id="greeting",
                normalized_pattern="早上好",
                raw_example="早上好",
                reader_hash=h1,
                confidence=0.85,
                auto_eligible=False,
            )["rule"]
            approved_g = store.approve_learned_rule(
                r_greet.rule_id,
                operator_username="lib1",
                match_type="regex",
                normalized_pattern=r"^(?:早上|中午|晚上)好[呀啊]?$",
            )
            assert approved_g is not None and approved_g.match_type == "regex"

            matcher = LearnedRuleMatcher(store.list_active_learned_rules())
            hit_g, stage_g = matcher.match_tier1("晚上好呀！")
            assert hit_g is not None and hit_g.target_kind == "greeting" and stage_g == "learned_regex"

        finally:
            store.close()


    def test_approve_pattern_edit_updates_raw_example(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db")
        try:
            h1 = hash_reader_for_quorum("acc1", "r1")
            cand = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="请问明天几点开门呀",
                raw_example="请问明天几点开门呀",
                reader_hash=h1,
                confidence=0.80,
                auto_eligible=False,
            )["rule"]
            approved = store.approve_learned_rule(
                cand.rule_id,
                operator_username="lib1",
                normalized_pattern="几点开门",
            )
            assert approved is not None
            assert approved.normalized_pattern == "几点开门"
            assert approved.raw_example == "几点开门"

            # Rebinding/saving without changing normalized_pattern keeps matching raw_example.
            cand2 = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="几点开馆",
                raw_example="几点开馆？",
                reader_hash=h1,
                confidence=0.82,
                auto_eligible=False,
            )["rule"]
            approved2 = store.approve_learned_rule(
                cand2.rule_id,
                operator_username="lib1",
                normalized_pattern="几点开馆",
            )
            assert approved2 is not None
            assert approved2.raw_example == "几点开馆？"

        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
