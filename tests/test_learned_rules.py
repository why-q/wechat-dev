"""Unit tests for feedback-enhancement learned routing rules, store methods, and writeback."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest

from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.learned_rules import (
    LearnedRule,
    LearnedRuleMatcher,
    export_learned_rules,
    hash_reader_for_quorum,
    normalize_learned_pattern,
    validate_exact_candidate,
    validate_regex_pattern,
)
from support_backend.presets import PresetCatalog, write_dynamic_preset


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

    def test_approve_regex_and_export_learned_rules(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db")
        static_dir = tmp_path / "static_corpus"
        target_dir = tmp_path / "dynamic_presets"
        static_dir.mkdir()
        write_dynamic_preset(
            static_dir,
            preset_id="preset_opening_hours",
            title="开馆时间",
            aliases=["开馆时间"],
            applicability="常规开馆时间",
            body="每天 8:00-22:00 开放。",
        )
        try:
            h1 = hash_reader_for_quorum("acc1", "r1")
            r_preset = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="啥时候开门",
                raw_example="啥时候开门",
                reader_hash=h1,
                confidence=0.82,
                auto_eligible=False,
            )["rule"]
            approved_p = store.approve_learned_rule(r_preset.rule_id, operator_username="lib1")
            assert approved_p is not None and approved_p.status == "active"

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

            lexicon_out = tmp_path / "learned-lexicon.json"
            report = export_learned_rules(
                active_rules=store.list_active_learned_rules(),
                static_corpus_dir=static_dir,
                target_presets_dir=target_dir,
                lexicon_out_path=lexicon_out,
            )
            assert len(report["updated_presets"]) == 1
            assert "啥时候开门" in report["updated_presets"][0]["added_aliases"]
            assert report["lexicon_rules_count"] == 1
            assert lexicon_out.is_file()
            lex_data = json.loads(lexicon_out.read_text(encoding="utf-8"))
            assert lex_data["rules"][0]["pattern"] == r"^(?:早上|中午|晚上)好[呀啊]?$"

            reloaded_catalog = PresetCatalog.from_corpus_dirs(static_dir, target_dir)
            assert reloaded_catalog.match_exact("啥时候开门？") is not None
        finally:
            store.close()

    def test_export_learned_rules_cli_dry_run_and_writeback(self) -> None:
        from support_backend.__main__ import main as cli_main

        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        db_path = tmp_path / "support.db"
        static_dir = tmp_path / "static_corpus"
        out_presets = tmp_path / "out_presets"
        lex_path = tmp_path / "lexicon.json"
        static_dir.mkdir()
        write_dynamic_preset(
            static_dir,
            preset_id="preset_opening_hours",
            title="开馆时间",
            aliases=["开馆时间"],
            applicability="常规开馆时间",
            body="每天 8:00-22:00 开放。",
        )
        store = SupportStore(db_path)
        try:
            r1 = store.record_learned_rule_candidate(
                target_kind="preset",
                target_id="preset_opening_hours",
                normalized_pattern="几点开门呀",
                raw_example="几点开门呀",
                reader_hash="h1",
                confidence=0.95,
                auto_eligible=True,
                auto_min_readers=1,
            )["rule"]
            assert r1.status == "active"
        finally:
            store.close()

        dry_stdout = io.StringIO()
        with contextlib.redirect_stdout(dry_stdout):
            rc_dry = cli_main(
                [
                    "export-learned-rules",
                    "--db",
                    str(db_path),
                    "--static-corpus",
                    str(static_dir),
                    "--to-presets",
                    str(out_presets),
                    "--lexicon-out",
                    str(lex_path),
                    "--dry-run",
                    "--json",
                ]
            )
        assert rc_dry == 0
        dry_out = json.loads(dry_stdout.getvalue())
        assert dry_out["dry_run"] is True
        assert not out_presets.exists()
        assert not lex_path.exists()

        real_stdout = io.StringIO()
        with contextlib.redirect_stdout(real_stdout):
            rc_real = cli_main(
                [
                    "export-learned-rules",
                    "--db",
                    str(db_path),
                    "--static-corpus",
                    str(static_dir),
                    "--to-presets",
                    str(out_presets),
                    "--lexicon-out",
                    str(lex_path),
                    "--json",
                ]
            )
        assert rc_real == 0
        real_out = json.loads(real_stdout.getvalue())
        assert len(real_out["updated_presets"]) == 1
        assert lex_path.is_file()
        assert PresetCatalog.from_corpus_dirs(static_dir, out_presets).match_exact("几点开门呀") is not None

    def test_export_learned_rules_permissions_and_cross_preset_collision(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        static_dir = tmp_path / "static_corpus"
        export_dir = tmp_path / "exported_presets"
        static_dir.mkdir(mode=0o755)
        write_dynamic_preset(
            static_dir,
            preset_id="preset_opening_hours",
            title="开馆时间",
            aliases=["开馆时间"],
            applicability="常规开馆时间",
            body="每天 8:00-22:00 开放。",
            file_mode=0o644,
            dir_mode=0o755,
        )
        write_dynamic_preset(
            static_dir,
            preset_id="preset_book_renew",
            title="图书续借",
            aliases=["图书续借"],
            applicability="常规图书续借",
            body="可在微信公众号自助续借一次。",
            file_mode=0o644,
            dir_mode=0o755,
        )

        rules = [
            # Collides with existing static alias owned by preset_opening_hours.
            LearnedRule(
                rule_id=10,
                target_kind="preset",
                target_id="preset_book_renew",
                match_type="exact",
                normalized_pattern="开馆时间",
                raw_example="开馆时间",
                status="active",
                source="human_approved",
            ),
            # Valid non-colliding alias for preset_book_renew.
            LearnedRule(
                rule_id=11,
                target_kind="preset",
                target_id="preset_book_renew",
                match_type="exact",
                normalized_pattern="怎么续借",
                raw_example="怎么续借",
                status="active",
                source="human_approved",
            ),
            # Two rules targeting different presets with the same new alias.
            LearnedRule(
                rule_id=12,
                target_kind="preset",
                target_id="preset_book_renew",
                match_type="exact",
                normalized_pattern="馆内服务",
                raw_example="馆内服务",
                status="active",
                source="human_approved",
            ),
            LearnedRule(
                rule_id=13,
                target_kind="preset",
                target_id="preset_opening_hours",
                match_type="exact",
                normalized_pattern="馆内服务",
                raw_example="馆内服务？",
                status="active",
                source="human_approved",
            ),
        ]

        report = export_learned_rules(
            active_rules=rules,
            static_corpus_dir=static_dir,
            target_presets_dir=export_dir,
        )
        assert stat.S_IMODE(export_dir.stat().st_mode) == 0o755
        assert len(report["updated_presets"]) == 1
        updated = report["updated_presets"][0]
        assert updated["preset_id"] == "preset_book_renew"
        assert updated["added_aliases"] == ["怎么续借", "馆内服务"]
        assert stat.S_IMODE(Path(updated["path"]).stat().st_mode) == 0o644

        skipped = report["skipped_conflicting_aliases"]
        assert len(skipped) == 2
        assert {(s["rule_id"], s["target_id"], s["conflict_preset_id"]) for s in skipped} == {
            (10, "preset_book_renew", "preset_opening_hours"),
            (13, "preset_opening_hours", "preset_book_renew"),
        }

        reloaded = PresetCatalog.from_corpus_dirs(static_dir, export_dir)
        assert reloaded.match_exact("开馆时间").preset_id == "preset_opening_hours"
        assert reloaded.match_exact("怎么续借").preset_id == "preset_book_renew"
        assert reloaded.match_exact("馆内服务").preset_id == "preset_book_renew"

        # In-place export into static_corpus must also write 0644 files and reload cleanly.
        inplace_report = export_learned_rules(
            active_rules=rules,
            static_corpus_dir=static_dir,
            target_presets_dir=static_dir,
        )
        assert len(inplace_report["updated_presets"]) == 1
        assert stat.S_IMODE(Path(inplace_report["updated_presets"][0]["path"]).stat().st_mode) == 0o644
        reloaded_inplace = PresetCatalog.from_corpus_dir(static_dir)
        assert reloaded_inplace.match_exact("开馆时间").preset_id == "preset_opening_hours"
        assert reloaded_inplace.match_exact("怎么续借").preset_id == "preset_book_renew"

    def test_approve_pattern_edit_updates_raw_example_and_export_ignores_stale_raw(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        static_dir = tmp_path / "static_corpus"
        export_dir = tmp_path / "exported_presets"
        static_dir.mkdir()
        write_dynamic_preset(
            static_dir,
            preset_id="preset_opening_hours",
            title="开馆时间",
            aliases=["开馆时间"],
            applicability="常规开馆时间",
            body="每天 8:00-22:00 开放。",
            file_mode=0o644,
            dir_mode=0o755,
        )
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

            # Include legacy stale DB row + leading-emoji raw_example to verify export hardening.
            legacy_stale = LearnedRule(
                rule_id=901,
                target_kind="preset",
                target_id="preset_opening_hours",
                match_type="exact",
                normalized_pattern="周末开门吗",
                raw_example="请问周末图书馆开门吗呀",
                status="active",
                source="human_approved",
            )
            leading_emoji = LearnedRule(
                rule_id=902,
                target_kind="preset",
                target_id="preset_opening_hours",
                match_type="exact",
                normalized_pattern="几点闭馆",
                raw_example="[微笑]几点闭馆",
                status="active",
                source="human_approved",
            )
            report = export_learned_rules(
                active_rules=[*store.list_active_learned_rules(), legacy_stale, leading_emoji],
                static_corpus_dir=static_dir,
                target_presets_dir=export_dir,
            )
            assert len(report["updated_presets"]) == 1
            added = report["updated_presets"][0]["added_aliases"]
            assert "几点开门" in added
            assert "请问明天几点开门呀" not in added
            assert "几点开馆？" in added
            assert "周末开门吗" in added
            assert "请问周末图书馆开门吗呀" not in added
            assert "几点闭馆" in added
            assert "[微笑]几点闭馆" not in added

            reloaded = PresetCatalog.from_corpus_dirs(static_dir, export_dir)
            assert reloaded.match_exact("几点开门") is not None
            assert reloaded.match_exact("请问明天几点开门呀") is None
            assert reloaded.match_exact("几点开馆") is not None
            assert reloaded.match_exact("周末开门吗") is not None
            assert reloaded.match_exact("几点闭馆") is not None
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
