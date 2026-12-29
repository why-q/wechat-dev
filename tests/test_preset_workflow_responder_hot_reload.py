from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.preset_workflow import (
    OpenAICompatiblePresetLLM,
    deterministic_preset_guardrails,
    generate_preset_proposal,
)
from support_backend.presets import PresetCatalog, render_preset_markdown, write_dynamic_preset
from support_backend.responder import SupportResponder
from support_backend.schema import FlushOutcome

class ResponderHotReloadTests(unittest.TestCase):
    def test_responder_reload_presets_picks_up_new_and_overridden_dynamic_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_dir = root / "static"
            dynamic_dir = root / "dynamic"
            static_dir.mkdir(parents=True, exist_ok=True)
            (static_dir / "1. 图书续借.md").write_text(
                render_preset_markdown(
                    preset_id="preset_book_renewal",
                    title="图书续借",
                    aliases=["图书续借"],
                    applicability="仅适用于常规图书续借流程咨询。",
                    body="旧版续借正文：每本书可续借一次。",
                ),
                encoding="utf-8",
            )

            store = SupportStore(root / "hot_reload.db", merge_enabled=False)
            try:
                catalog = PresetCatalog.from_corpus_dirs(static_dir, dynamic_dir)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=catalog,
                    corpus_dir=static_dir,
                    dynamic_presets_dir=dynamic_dir,
                )
                self.assertEqual(len(responder.preset_catalog.presets), 1)
                self.assertIsNone(responder.preset_catalog.match_exact("怎么连馆内WiFi"))

                # Publish a new dynamic preset and an override for an existing static preset.
                write_dynamic_preset(
                    dynamic_dir,
                    preset_id="preset_book_renewal",
                    title="图书续借",
                    aliases=["图书续借", "线上续借"],
                    applicability="仅适用于常规图书续借流程咨询。",
                    body="新版续借正文：网页或服务号均可续借一次（15天）。",
                )
                write_dynamic_preset(
                    dynamic_dir,
                    preset_id="preset_wifi",
                    title="馆内无线网",
                    aliases=["怎么连馆内WiFi"],
                    applicability="仅适用于咨询图书馆无线网接入方式。",
                    body="请连接 STU-WLAN 并使用统一身份认证登录。",
                )

                count = responder.reload_presets()
                self.assertEqual(count, 2)
                self.assertEqual(responder.preset_catalog.get_by_id("preset_book_renewal").is_dynamic, True)
                self.assertIn("新版续借正文", responder.preset_catalog.get_by_id("preset_book_renewal").body)

                # Verify live triage immediately hits the newly hot-reloaded exact aliases!
                payload_new = {
                    "to_user": "gh_lib",
                    "from_user": "o_hot",
                    "msg_type": "text",
                    "msg_id": "m_hot_1",
                    "content": "怎么连馆内WiFi？",
                }
                res = store.ingest_event(payload_new, classify_message("text", payload_new["content"]))
                outcome = FlushOutcome(
                    batch=res.batch,
                    event_seqs=(res.seq,),
                    route_stage="ready_for_triage",
                )
                plan = asyncio.run(responder.triage(outcome))
                self.assertEqual(plan.stage_path, "exact_alias")
                self.assertEqual(plan.preset_id, "preset_wifi")
                self.assertIn("STU-WLAN", plan.reply_text)

                payload_merged = {
                    "to_user": "gh_lib",
                    "from_user": "o_hot2",
                    "msg_type": "text",
                    "msg_id": "m_hot_2",
                    "content": "线上续借",
                }
                res2 = store.ingest_event(payload_merged, classify_message("text", payload_merged["content"]))
                outcome2 = FlushOutcome(
                    batch=res2.batch,
                    event_seqs=(res2.seq,),
                    route_stage="ready_for_triage",
                )
                plan2 = asyncio.run(responder.triage(outcome2))
                self.assertEqual(plan2.stage_path, "exact_alias")
                self.assertEqual(plan2.preset_id, "preset_book_renewal")
                self.assertIn("新版续借正文", plan2.reply_text)
            finally:
                store.close()

    def test_evaluate_and_generate_preset_proposal_skips_short_and_non_reusable_replies(self):
        from support_backend.preset_workflow import evaluate_and_generate_preset_proposal

        catalog = PresetCatalog(())
        # Very short reply skips LLM entirely
        called = [0]

        def counting_llm(_s: str, _u: str) -> dict[str, object]:
            called[0] += 1
            return {"should_create_draft": True, "title": "不应触发"}

        self.assertIsNone(
            evaluate_and_generate_preset_proposal(
                question="帮我看看",
                staff_reply="好的已处理",
                catalog=catalog,
                llm_fn=counting_llm,
            )
        )
        self.assertEqual(called[0], 0)

        # LLM returning should_create_draft=False skips draft creation
        skipped = evaluate_and_generate_preset_proposal(
            question="我的学号借书权限异常",
            staff_reply="已核对您的个人借阅账户，现已为您单独恢复借阅权限。",
            catalog=catalog,
            llm_fn=lambda _s, _u: {
                "should_create_draft": False,
                "skip_reason": "纯个人账户特例处理，无通用公共规则",
            },
        )
        self.assertIsNone(skipped)

        # LLM returning should_create_draft=True produces a normalized proposal
        created = evaluate_and_generate_preset_proposal(
            question="静音舱怎么预约",
            staff_reply="静音舱可以通过图书馆预约小程序提前一天预约，每次最多使用两小时。",
            catalog=catalog,
            llm_fn=lambda _s, _u: {
                "should_create_draft": True,
                "mode": "create",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": ["静音舱", "静音舱预约"],
                "applicability": "适用于读者咨询图书馆静音舱预约方式与时长。",
                "body": "静音舱可通过图书馆预约小程序提前 1 天预约，每次最多使用 2 小时。",
                "note": "通用空间预约规则",
            },
        )
        self.assertIsNotNone(created)
        assert created is not None
        self.assertEqual(created.preset_id, "preset_silent_pod")
        self.assertEqual(created.title, "静音舱预约")

    def test_extract_json_object_handles_think_fences_multiple_braces_newlines_and_trailing_commas(self):
        from support_backend.shared import extract_json_object

        # 1) <think> block containing curly braces + prose + markdown json fence
        raw1 = (
            "<think>先检查示例 {foo: bar} 再整理输出</think>\n"
            "好的，下面是整理结果：\n"
            "```json\n"
            '{"outcome": "unsupported", "note": "第一行\n第二行",}\n'
            "```\n"
            "希望有帮助。"
        )
        parsed1 = extract_json_object(raw1)
        self.assertEqual(parsed1["outcome"], "unsupported")
        self.assertIn("第二行", parsed1["note"])

        # 2) Multiple brace objects in prose -> takes the final valid dict
        raw2 = '示例格式 {"example": 1}，实际返回 {"outcome": "answered", "source_index": 2}'
        parsed2 = extract_json_object(raw2)
        self.assertEqual(parsed2["outcome"], "answered")
        self.assertEqual(parsed2["source_index"], 2)

        # 3) Pure non-JSON text raises ValueError cleanly
        with self.assertRaises(ValueError):
            extract_json_object("资料中未提及静音舱预约规则。")

    def test_preset_filename_collision_disambiguates_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            dyn_dir = Path(tmp) / "dynamic"
            p1 = write_dynamic_preset(
                dyn_dir,
                preset_id="preset_wifi_campus_a",
                title="馆内无线网络",
                aliases=["桑浦山WiFi"],
                applicability="仅适用于桑浦山校区无线网络常规咨询。",
                body="桑浦山校区请连接 STU-WLAN 登录。",
            )
            p2 = write_dynamic_preset(
                dyn_dir,
                preset_id="preset_wifi_campus_b",
                title="馆内无线网络",
                aliases=["东海岸WiFi"],
                applicability="仅适用于东海岸校区无线网络常规咨询。",
                body="东海岸校区请连接 STU-WLAN 登录。",
            )
            self.assertNotEqual(p1, p2)
            self.assertIn("preset_wifi_campus_b", p2.name)
            self.assertTrue(p1.is_file())
            self.assertTrue(p2.is_file())
            catalog = PresetCatalog.from_corpus_dirs(None, dyn_dir)
            self.assertEqual(len(catalog.presets), 2)
            self.assertIsNotNone(catalog.get_by_id("preset_wifi_campus_a"))
            self.assertIsNotNone(catalog.get_by_id("preset_wifi_campus_b"))

    def test_should_create_draft_rejects_string_false_and_missing_key(self):
        from support_backend.preset_workflow import evaluate_and_generate_preset_proposal

        catalog = PresetCatalog(())
        base_kwargs = {
            "question": "静音舱怎么预约",
            "staff_reply": "静音舱可以通过图书馆预约小程序提前一天预约，每次最多使用两小时。",
            "catalog": catalog,
        }
        # String "false" MUST NOT evaluate truthy.
        self.assertIsNone(
            evaluate_and_generate_preset_proposal(
                **base_kwargs,
                llm_fn=lambda _s, _u: {"should_create_draft": "false", "title": "不应创建"},
            )
        )
        # Missing key MUST default to False (do NOT create).
        self.assertIsNone(
            evaluate_and_generate_preset_proposal(
                **base_kwargs,
                llm_fn=lambda _s, _u: {"title": "缺少标志位不应创建", "body": "正文内容"},
            )
        )
        # Explicit lowercase string "true" is accepted.
        ok_str = evaluate_and_generate_preset_proposal(
            **base_kwargs,
            llm_fn=lambda _s, _u: {
                "should_create_draft": "true",
                "mode": "create",
                "preset_id": "preset_silent_pod_str",
                "title": "静音舱预约",
                "aliases": ["静音舱预约"],
                "applicability": "适用于读者咨询图书馆静音舱预约规则。",
                "body": "静音舱可通过预约小程序提前 1 天预约。",
            },
        )
        self.assertIsNotNone(ok_str)

    def test_dashed_spaced_mobile_pii_and_official_library_email_allowlist(self):
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

        # Hyphen-separated and space-separated Chinese mobile numbers MUST be caught as PII.
        for mobile in ("138-1234-5678", "138 1234 5678"):
            reasons = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_mobile_sep",
                title="联系方式说明",
                aliases=["联系方式说明"],
                applicability="仅适用于咨询图书馆公开联系方式。",
                body=f"如需咨询请联系负责人 {mobile} 办理。",
                catalog=catalog,
            )
            self.assertTrue(any("手机号" in r for r in reasons), f"missed mobile {mobile}: {reasons}")

        # Official library @stu.edu.cn / @lib.stu.edu.cn contact emails MUST pass guardrails.
        official_ok = deterministic_preset_guardrails(
            mode="create",
            target_preset_id="",
            preset_id="preset_email_consult",
            title="邮件咨询服务",
            aliases=["邮件咨询", "图书馆邮箱"],
            applicability="仅适用于读者查询图书馆官方咨询邮箱与网络中心支持邮箱。",
            body=(
                "读者可通过邮件联系学科服务部咨询台 o_refslib@stu.edu.cn，"
                "WebVPN 账号问题可联系 stunic@stu.edu.cn 或 ref@lib.stu.edu.cn。"
            ),
            catalog=catalog,
        )
        self.assertEqual(official_ok, [])

        # Personal / third-party emails MUST remain rejected.
        personal_bad = deterministic_preset_guardrails(
            mode="create",
            target_preset_id="",
            preset_id="preset_personal_mail",
            title="邮件咨询测试",
            aliases=["邮件测试"],
            applicability="仅用于测试非官方邮箱拦截。",
            body="如需帮助请发邮件到 personal.student@gmail.com 联系。",
            catalog=catalog,
        )
        self.assertTrue(any("邮箱" in r for r in personal_bad))

        # Numbers separated by newlines MUST NOT false-match as mobile phone numbers.
        newline_ok = deterministic_preset_guardrails(
            mode="create",
            target_preset_id="",
            preset_id="preset_newline_nums",
            title="分馆楼层与书架编号",
            aliases=["书架编号规则"],
            applicability="仅适用于查询书架与楼层编号分布说明。",
            body="南区书架起始编号 138\n1234 区为文学类\n5678 区为历史类。",
            catalog=catalog,
        )
        self.assertEqual(newline_ok, [])

        # Tab-separated mobile on the SAME line MUST still be caught.
        tab_bad = deterministic_preset_guardrails(
            mode="create",
            target_preset_id="",
            preset_id="preset_tab_mobile",
            title="联系方式说明",
            aliases=["联系方式说明"],
            applicability="仅适用于咨询图书馆公开联系方式。",
            body="如需咨询请联系 138\t1234\t5678 办理。",
            catalog=catalog,
        )
        self.assertTrue(any("手机号" in r for r in tab_bad))

    def test_url_regex_blocks_adjacent_pii_and_reserved_none_preset_id(self) -> None:
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

        # 1) URL immediately followed by Chinese text or comma + phone / email / student ID MUST NOT bypass PII checks.
        for body, expected_token in (
            ("详见https://www.lib.stu.edu.cn/guide请联系13812345678咨询", "手机号"),
            ("参考https://www.lib.stu.edu.cn/guide,personal.reader@gmail.com发送邮件", "邮箱"),
            ("详情见https://www.lib.stu.edu.cn/guide学号2023102488核实", "学号"),
            ("详见https://www.lib.stu.edu.cn/guide,13812345678", "手机号"),
        ):
            reasons = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_url_pii_bypass",
                title="借阅指南测试",
                aliases=["借阅指南测试"],
                applicability="仅用于测试 URL 紧邻敏感信息拦截。",
                body=body,
                catalog=catalog,
            )
            self.assertTrue(
                any(expected_token in r for r in reasons),
                f"expected {expected_token!r} rejection for {body!r}, got {reasons}",
            )

        # 2) Valid URL containing 8+ digits followed immediately by Chinese punctuation MUST still pass.
        valid_url_reasons = deterministic_preset_guardrails(
            mode="create",
            target_preset_id="",
            preset_id="preset_url_valid_digits",
            title="电子资源访问说明",
            aliases=["电子资源访问说明"],
            applicability="仅适用于咨询校外访问图书馆电子资源入口与规则。",
            body="请访问https://www.lib.stu.edu.cn/article-20260101.html，按页面说明使用校园统一身份认证登录。",
            catalog=catalog,
        )
        self.assertEqual(valid_url_reasons, [])

        # 3) Reserved preset_id 'none' (any case) MUST be rejected deterministically and avoided by proposal normalizer.
        for bad_id in ("none", "None", "NONE"):
            none_reasons = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id=bad_id,
                title="常规服务咨询",
                aliases=["常规服务咨询"],
                applicability="仅适用于读者咨询常规公开服务流程说明。",
                body="请登录图书馆主页查看常规服务指南与开放时间。",
                catalog=catalog,
            )
            self.assertTrue(
                any("保留" in r and "none" in r.lower() for r in none_reasons),
                f"expected reserved-none rejection for {bad_id!r}, got {none_reasons}",
            )

        proposal = generate_preset_proposal(
            question="怎么借阅期刊？",
            staff_reply="请携带校园卡到现刊阅览室按规定登记借阅。",
            catalog=catalog,
            llm_fn=lambda _s, _u: {
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "none",
                "title": "期刊借阅规则",
                "aliases": ["期刊借阅"],
                "applicability": "仅适用于读者咨询图书馆现刊借阅基本规则。",
                "body": "请携带校园卡到现刊阅览室按规定登记借阅。",
                "note": "",
            },
        )
        self.assertNotEqual(proposal.preset_id.lower(), "none")
        self.assertTrue(proposal.preset_id.startswith("preset_draft_"))

    def test_openai_compatible_preset_llm_ssrf_pinning_env_allow_private_and_http_exception(self) -> None:
        import http.client
        import io
        import socket
        from urllib import error as urllib_error

        # 1) DNS rebinding to loopback is blocked at connection time.
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
            rebind_client = OpenAICompatiblePresetLLM(
                api_base="https://rebind.example.com/v1",
                api_key="sk-test",
                model="test-chat",
                timeout_seconds=3.0,
            )
            fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
            with (
                patch("support_backend.shared.socket.getaddrinfo", return_value=fake_dns),
                patch("support_backend.shared.socket.create_connection") as mock_connect,
            ):
                with self.assertRaises(RuntimeError) as ctx_ssrf:
                    rebind_client.complete_json("sys", "usr")
            self.assertIn("LLM 请求失败", str(ctx_ssrf.exception))
            mock_connect.assert_not_called()

        # 2) Explicit env SUPPORT_ALLOW_PRIVATE_MODEL_URLS=1 works even when os.environ sets it to 0.
        class OkHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                encoded = json.dumps(
                    {"choices": [{"message": {"content": '{"passed": true}'}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
                env_client = OpenAICompatiblePresetLLM(
                    env={
                        "RAG_LLM_API_BASE": f"http://127.0.0.1:{port}/v1",
                        "RAG_LLM_API_KEY": "sk-local",
                        "RAG_LLM_MODEL": "local-chat",
                        "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1",
                    },
                    timeout_seconds=3.0,
                )
                self.assertTrue(env_client.is_configured)
                self.assertEqual(env_client.complete_json("sys", "usr"), {"passed": True})
        finally:
            server.shutdown()
            server.server_close()

        # 3) http.client.HTTPException (IncompleteRead / BadStatusLine) becomes RuntimeError on both initial & retry.
        llm = OpenAICompatiblePresetLLM(
            api_base="https://api.example.com/v1",
            api_key="sk-test",
            model="test-chat",
            timeout_seconds=3.0,
        )
        for exc_obj in (
            http.client.IncompleteRead(b"partial"),
            http.client.BadStatusLine("garbage"),
        ):
            with patch("support_backend.preset_workflow._NO_REDIRECT_OPENER.open", side_effect=exc_obj):
                with self.assertRaises(RuntimeError) as ctx_init:
                    llm.complete_json("sys", "usr")
            self.assertIn("LLM 请求失败", str(ctx_init.exception))

        err_400 = urllib_error.HTTPError(
            "https://api.example.com/v1/chat/completions",
            400,
            "Bad Request",
            {},
            io.BytesIO(b"response_format json_object unsupported"),
        )
        with patch(
            "support_backend.preset_workflow._NO_REDIRECT_OPENER.open",
            side_effect=[err_400, http.client.IncompleteRead(b"truncated")],
        ):
            with self.assertRaises(RuntimeError) as ctx_retry:
                llm.complete_json("sys", "usr")
        self.assertIn("LLM 请求失败", str(ctx_retry.exception))

if __name__ == "__main__":
    unittest.main()
