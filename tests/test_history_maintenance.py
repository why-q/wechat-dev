"""Tests for admin history clear, one-click backup, and sanitized feedback document export."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from urllib.parse import urlencode
import zipfile

from fastapi import FastAPI

import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend.auth import PERM_CLOSE_CASE, PERM_VIEW_WORKBENCH
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE, create_dashboard_router
from support_backend.db import OPERATIONAL_HISTORY_TABLES
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient, _basic_auth


def _seed_full_store(store: SupportStore) -> dict[str, int]:
    """Populate every operational history table plus every preserved config/auth/log table."""
    # 1. Operational history tables
    q_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-1",
            "msg_type": "text",
            "msg_id": "msg-q-1",
            "content": "请问图书馆几点闭馆？",
        },
        FilterDecision(category="question", reason="normal", normalized_text="请问图书馆几点闭馆"),
    )
    assert q_res.batch is not None
    batch_id = q_res.batch.batch_id

    em_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-2",
            "msg_type": "text",
            "msg_id": "msg-em-1",
            "content": "三楼漏水了非常紧急",
        },
        FilterDecision(category="emergency", reason="urgent", normalized_text="三楼漏水了非常紧急"),
    )
    assert em_res.staff_case_id is not None
    case_id = em_res.staff_case_id

    fb_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-3",
            "msg_type": "text",
            "msg_id": "msg-fb-1",
            "content": "建议增加东海岸馆自习区插座\n另外空调温度偏低",
        },
        FilterDecision(
            category="feedback",
            reason="suggestion",
            normalized_text="建议增加东海岸馆自习区插座\n另外空调温度偏低",
        ),
    )
    assert fb_res.feedback_id is not None

    store.set_active_clarification(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        original_batch_id=batch_id,
        original_question="续借失败怎么办",
        clarify_prompt="请问提示什么错误？",
    )
    run_id = store.record_triage_run(
        batch_id=batch_id,
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        generation=1,
        clarified_already=False,
        stage_path="tier2_short",
        decision_route="tier2",
        decision_confidence=0.91,
        reply_preview="主馆闭馆时间为 22:30。",
        staff_case_id=case_id,
    )
    store.upsert_triage_feedback(
        run_id=run_id,
        expected_route="tier1_preset",
        note="应命中开馆时间模板",
        operator_username="admin",
    )
    store.record_outbound_reply(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        trigger_kind="tier2_short",
        trigger_ref_id=batch_id,
        content="主馆每日开放至 22:30。",
        delivery_mode="direct_https",
        status="sent",
    )

    # 2. Preserved tables (must survive history clear)
    store.enroll_allowlist(account_id="official-acct", reader_id="openid-allow-1", source="admin")
    store.create_dashboard_user(
        username="lib_keep",
        password="keep-pass-123",
        display_name="保留馆员",
        role="librarian",
        permissions=[PERM_VIEW_WORKBENCH],
    )
    store.create_dashboard_session("lib_keep", "librarian")
    store.create_preset_draft(
        source_case_id=case_id,
        source_event_seq=q_res.seq,
        source_question="续借怎么操作",
        staff_reply="登录微信菜单续借",
        preset_id="keep_preset",
        title="保留草稿",
        body="正文",
        created_by="admin",
    )
    store.create_manual_learned_rule(
        target_kind="greeting",
        target_id="greeting",
        match_type="exact",
        pattern="早安呀",
        operator_username="admin",
    )
    store.set_builtin_template_override("greeting", "您好，图书馆智能客服为您服务！", operator_username="admin")
    store.record_service_health_checks(
        [
            {
                "service_key": "sqlite",
                "probe_mode": "light",
                "status": "ok",
                "latency_ms": 2,
                "summary": "SQLite 正常",
            }
        ]
    )
    store.record_system_log(
        level="info",
        component="system",
        event="seed.ready",
        summary="测试保留日志",
    )
    return {
        "max_seq": fb_res.seq,
        "max_run_id": run_id,
        "case_id": case_id,
    }


class HistoryMaintenanceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def test_clear_operational_history_wipes_all_history_preserves_config_and_monotonic_ids(self) -> None:
        seeded = _seed_full_store(self.store)
        before = self.store.history_table_counts()
        for table in OPERATIONAL_HISTORY_TABLES:
            self.assertGreater(before[table], 0, f"expected non-zero seed rows in {table}")

        deleted = self.store.clear_operational_history()
        self.assertEqual(deleted, before)

        after = self.store.history_table_counts()
        for table in OPERATIONAL_HISTORY_TABLES:
            self.assertEqual(after[table], 0, f"expected 0 rows after clear in {table}")

        # Preserved tables must remain completely intact
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("lib_keep"))
        self.assertEqual(len(self.store.list_preset_drafts()), 1)
        self.assertEqual(len(self.store.list_learned_rules()), 1)
        self.assertIn("greeting", self.store.get_builtin_template_overrides())
        self.assertGreaterEqual(self.store.query_system_logs()["total"], 1)
        with self.store._lock:
            hc_cnt = int(self.store._conn.execute("SELECT COUNT(*) FROM service_health_checks").fetchone()[0])
            sess_cnt = int(self.store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0])
        self.assertEqual(hc_cnt, 1)
        self.assertEqual(sess_cnt, 1)

        # Sequences must remain strictly monotonic (no cursor stalls for flow radar / notifications)
        post_res = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-post-1",
                "msg_type": "text",
                "msg_id": "msg-post-1",
                "content": "清空后的新提问",
            },
            FilterDecision(category="question", reason="normal", normalized_text="清空后的新提问"),
        )
        self.assertGreater(post_res.seq, seeded["max_seq"])
        assert post_res.batch is not None
        post_run = self.store.record_triage_run(
            batch_id=post_res.batch.batch_id,
            account_id="official-acct",
            reader_id="openid-post-1",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
        )
        self.assertGreater(post_run, seeded["max_run_id"])

    def test_export_sqlite_backup_and_export_feedbacks_sanitized(self) -> None:
        _seed_full_store(self.store)
        backup_path = self.root / "snapshot.sqlite"
        counts = self.store.export_sqlite_backup(backup_path)
        self.assertGreater(counts["inbound_events"], 0)
        self.assertTrue(backup_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(backup_path).st_mode), 0o600)

        conn = sqlite3.connect(str(backup_path))
        try:
            in_cnt = int(conn.execute("SELECT COUNT(*) FROM inbound_events").fetchone()[0])
            user_cnt = int(conn.execute("SELECT COUNT(*) FROM dashboard_users").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(in_cnt, counts["inbound_events"])
        self.assertEqual(user_cnt, 1)

        items, truncated = self.store.export_feedbacks(limit=10)
        self.assertFalse(truncated)
        self.assertEqual(len(items), 1)
        self.assertNotIn("reader_id", items[0])
        self.assertNotIn("account_id", items[0])
        self.assertIn("东海岸馆", items[0]["content"])

    def test_pipeline_clear_operational_history_cancels_inflight_tasks(self) -> None:
        _seed_full_store(self.store)
        pipeline = SupportPipeline(self.store)

        async def _run() -> dict[str, int]:
            started = asyncio.Event()

            async def _hang() -> None:
                started.set()
                await asyncio.sleep(60)

            dummy_task = asyncio.create_task(_hang())
            await started.wait()
            pipeline._active_tasks[999] = (1, dummy_task)
            deleted = await pipeline.clear_operational_history()
            self.assertTrue(dummy_task.cancelled())
            self.assertEqual(pipeline._active_tasks, {})
            return deleted

        deleted = asyncio.run(_run())
        self.assertGreater(deleted["inbound_events"], 0)
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

    def test_relay_event_store_snapshot_and_clear_all_keeps_seq_monotonic(self) -> None:
        log_path = self.root / "relay-events.jsonl"
        rstore = relay_receiver.RelayEventStore(log_path)
        self.assertIsNone(rstore.snapshot_bytes())
        dup1, seq1 = rstore.record_event({"msg_id": "m1", "msg_type": "text", "content": "hi"}, client_ip="127.0.0.1")
        dup2, seq2 = rstore.record_event({"msg_id": "m2", "msg_type": "text", "content": "yo"}, client_ip="127.0.0.1")
        self.assertFalse(dup1)
        self.assertFalse(dup2)
        self.assertEqual(seq2, 2)
        snap = rstore.snapshot_bytes()
        assert snap is not None
        self.assertIn(b'"msg_id":"m1"', snap)

        cleared = rstore.clear_all()
        self.assertEqual(cleared, 2)
        self.assertEqual(log_path.read_text(encoding="utf-8"), "")
        self.assertEqual(rstore.recent_events(), [])

        # Same msg_id after clear is accepted fresh with strictly higher seq
        dup3, seq3 = rstore.record_event({"msg_id": "m1", "msg_type": "text", "content": "again"}, client_ip="127.0.0.1")
        self.assertFalse(dup3)
        self.assertEqual(seq3, 3)


class HistoryMaintenanceRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.relay_store.record_event(
            {"msg_id": "relay-1", "msg_type": "text", "from_user": "openid-r1", "content": "hello"},
            client_ip="127.0.0.1",
        )
        _seed_full_store(self.store)

        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        self.client = _ASGIClient(self.app)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _admin_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("admin", "admin-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def _librarian_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("librarian", "librarian-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def test_admin_page_renders_maintenance_panel_and_phrase(self) -> None:
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="history-maintenance"', resp.text)
        self.assertIn("一键备份全部数据", resp.text)
        self.assertIn("/dashboard/admin/history/backup", resp.text)
        self.assertIn("/dashboard/admin/history/clear", resp.text)
        self.assertIn("/dashboard/feedback/export?format=md", resp.text)
        self.assertIn(CLEAR_HISTORY_CONFIRM_PHRASE, resp.text)
        self.assertIn('id="history-clear-submit" type="submit" disabled', resp.text)

    def test_clear_history_rbac_csrf_phrase_validation_and_execution(self) -> None:
        valid_body = urlencode(
            {"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}
        ).encode("utf-8")

        # 1) Librarian strictly forbidden (403)
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 2) Cross-origin admin rejected (403)
        bad_origin_headers = self._admin_headers(same_origin=True)
        bad_origin_headers["origin"] = "https://evil.example"
        csrf_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=bad_origin_headers,
        )
        self.assertEqual(csrf_resp.status_code, 403)

        # 3) Missing confirm checkbox rejected
        no_chk = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(no_chk.status_code, 303)
        self.assertIn("result=history-clear-invalid", no_chk.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 4) Wrong / partial phrase rejected
        bad_phrase = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm": "yes", "confirm_phrase": "我明白此操作不可逆"}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(bad_phrase.status_code, 303)
        self.assertIn("result=history-clear-invalid", bad_phrase.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 5) Valid admin + same-origin + checkbox + exact phrase clears history & relay log
        ok_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(ok_resp.status_code, 303)
        loc = ok_resp.headers["location"]
        self.assertIn("result=history-cleared", loc)
        self.assertIn("relay=1", loc)

        # Operational history & relay log empty; config & audit logs preserved
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.recent_events(), [])
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("lib_keep"))
        logs = self.store.query_system_logs(q="清空全部历史记录")["items"]
        self.assertTrue(any(item.event == "history.cleared" for item in logs))

        # Redirect target renders success notice
        after_page = self.client.request("GET", loc, headers=self._admin_headers())
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("已永久清空全部对话与分流历史记录", after_page.text)

    def test_admin_one_click_backup_zip_contents_and_rbac(self) -> None:
        # Librarian forbidden
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)

        # Cross-origin forbidden
        bad_headers = self._admin_headers(same_origin=True)
        bad_headers["origin"] = "https://evil.example"
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/backup", headers=bad_headers).status_code,
            403,
        )

        # Admin backup succeeds with valid zip containing sqlite, manifest, and relay log
        resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertIn("attachment; filename=\"wechat-support-backup-", resp.headers["content-disposition"])

        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"support.sqlite", "backup-manifest.json", "relay-events.jsonl"})
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertEqual(manifest["operator"], "admin")
            self.assertTrue(manifest["includes_relay_log"])
            self.assertGreater(manifest["history_total_rows"], 0)

            extracted_db = self.root / "restored.sqlite"
            extracted_db.write_bytes(zf.read("support.sqlite"))
            conn = sqlite3.connect(str(extracted_db))
            try:
                fb_cnt = int(conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0])
            finally:
                conn.close()
            self.assertEqual(fb_cnt, 1)

        logs = self.store.query_system_logs(q="一键备份")["items"]
        self.assertTrue(any(item.event == "history.backed_up" for item in logs))

    def test_feedback_export_markdown_and_csv_sanitized_full_count_and_rbac(self) -> None:
        # Seed 24 additional feedbacks (total 25 > 20 dashboard display cap) including formula payload
        for idx in range(24):
            text = "=CMD|'/C calc'!A0" if idx == 0 else f"第 {idx + 1} 条馆舍建议"
            self.store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": f"openid-hidden-fb-{idx}",
                    "msg_type": "text",
                    "msg_id": f"msg-fb-extra-{idx}",
                    "content": text,
                },
                FilterDecision(category="feedback", reason="suggestion", normalized_text=text),
            )

        # User without view_workbench permission is rejected (403)
        self.store.create_dashboard_user(
            username="no_wb_user",
            password="pass-no-wb-123",
            role="librarian",
            permissions=[PERM_CLOSE_CASE],
        )
        no_wb_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={"authorization": _basic_auth("no_wb_user", "pass-no-wb-123")},
        )
        self.assertEqual(no_wb_resp.status_code, 403)

        # Cross-site fetch rejected
        cross = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={**self._librarian_headers(), "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(cross.status_code, 403)

        # Invalid format rejected
        bad_fmt = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=docx",
            headers=self._librarian_headers(),
        )
        self.assertEqual(bad_fmt.status_code, 400)

        # Markdown export by librarian returns all 25 feedbacks, zero OpenIDs
        md_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers=self._librarian_headers(),
        )
        self.assertEqual(md_resp.status_code, 200)
        self.assertIn("text/markdown", md_resp.headers["content-type"])
        self.assertEqual(md_resp.headers["cache-control"], "no-store")
        self.assertEqual(md_resp.headers["x-export-count"], "25")
        self.assertIn('attachment; filename="library-feedback-', md_resp.headers["content-disposition"])
        self.assertIn("# 图书馆智能客服 · 读者意见反馈文档", md_resp.text)
        self.assertIn("> 建议增加东海岸馆自习区插座", md_resp.text)
        self.assertIn("> 另外空调温度偏低", md_resp.text)
        self.assertIn("第 24 条馆舍建议", md_resp.text)
        self.assertNotIn("openid-secret-reader", md_resp.text)
        self.assertNotIn("openid-hidden-fb", md_resp.text)
        self.assertNotIn("official-acct", md_resp.text)

        # CSV export includes UTF-8 BOM, sanitizes spreadsheet formulas, zero OpenIDs
        csv_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=csv",
            headers=self._admin_headers(),
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.headers["content-type"])
        self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
        csv_text = csv_resp.content.decode("utf-8-sig")
        self.assertIn("反馈编号,提交时间(UTC+8),状态,反馈内容,馆员备注", csv_text)
        self.assertIn("'=CMD|'/C calc'!A0", csv_text)
        self.assertNotIn("openid-hidden-fb", csv_text)

        # Librarian workbench renders feedback export links and full total chip
        lib_page = self.client.request("GET", "/dashboard/librarian", headers=self._librarian_headers())
        self.assertEqual(lib_page.status_code, 200)
        self.assertIn("/dashboard/feedback/export?format=md", lib_page.text)
        self.assertIn("/dashboard/feedback/export?format=csv", lib_page.text)
        self.assertIn("近期 20 / 共 25 条", lib_page.text)

        export_logs = self.store.query_system_logs(q="意见反馈文档")["items"]
        self.assertTrue(any(item.event == "feedback.exported" for item in export_logs))

    def test_admin_inline_script_phrase_unlock_logic_and_csp(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        # Verify CSP header embeds exact SHA-256 of _ADMIN_ALLOWLIST_SCRIPT
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertIn(f"'sha256-{dashboard_module._ADMIN_SCRIPT_SHA256}'", resp.headers["content-security-policy"])

        harness = f"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function mkInput(attrs) {{
  const listeners = {{}};
  return {{
    checked: false,
    value: '',
    disabled: true,
    textContent: '',
    classList: {{ map: {{}}, toggle(k, v) {{ this.map[k] = Boolean(v); }} }},
    getAttribute(k) {{ return attrs[k] || null; }},
    addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    fire(ev) {{ (listeners[ev] || []).forEach((fn) => fn()); }},
  }};
}}
const expected = {json.dumps(CLEAR_HISTORY_CONFIRM_PHRASE, ensure_ascii=False)};
const chk = mkInput({{}});
const phrase = mkInput({{ 'data-expected': expected }});
const submit = mkInput({{}});
const hint = mkInput({{}});
const byId = {{
  'history-clear-check': chk,
  'history-clear-phrase': phrase,
  'history-clear-submit': submit,
  'history-clear-hint': hint,
}};
global.document = {{
  getElementById(id) {{ return byId[id] || null; }},
  querySelectorAll() {{ return []; }},
}};
eval(src);
const states = [];
states.push({{ step: 'init', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = true; chk.fire('change');
states.push({{ step: 'checked_only', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '我明白此操作不可逆'; phrase.fire('input');
states.push({{ step: 'partial_phrase', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '  ' + expected + '  '; phrase.fire('input');
states.push({{ step: 'matched', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = false; chk.fire('change');
states.push({{ step: 'unchecked', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
console.log(JSON.stringify(states));
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._ADMIN_ALLOWLIST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        states = {row["step"]: row for row in json.loads(raw)}
        self.assertTrue(states["init"]["disabled"])
        self.assertTrue(states["checked_only"]["disabled"])
        self.assertTrue(states["partial_phrase"]["disabled"])
        self.assertFalse(states["matched"]["disabled"])
        self.assertTrue(states["matched"]["ready"])
        self.assertTrue(states["unchecked"]["disabled"])


if __name__ == "__main__":
    unittest.main()
