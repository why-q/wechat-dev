from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.llm_client import (
    ModelRouterError,
    UnifiedModelRouter,
    _default_openai_chat_caller,
    _extract_responses_output_text,
    _is_param_compatibility_error,
    build_reasoning_kwargs,
)
from support_backend.model_config import SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouter(_TestUnifiedModelRouterSupport):
    def test_build_reasoning_kwargs_supports_openai_and_deepseek_styles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            rm1 = reg.resolve_model("m_chat_1")
            rm2 = reg.resolve_model("m_chat_2")
            assert rm1 is not None and rm2 is not None
            self.assertEqual(
                build_reasoning_kwargs(rm1),
                {"extra_body": {"thinking": {"type": "enabled"}, "enable_thinking": True, "reasoning_effort": "low"}},
            )
            self.assertEqual(build_reasoning_kwargs(rm2), {"reasoning_effort": "medium"})

    def test_partial_answers_fail_over_instead_of_reaching_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = UnifiedModelRouter(self._make_registry(tmp))
            for reason in ("length", "content_filter"):
                with self.subTest(reason=reason), patch("openai.OpenAI") as client:
                    client.return_value.chat.completions.create.side_effect = [
                        MagicMock(choices=[MagicMock(finish_reason=reason, message=MagicMock(content="每日开放至"))]),
                        MagicMock(choices=[MagicMock(finish_reason="stop", message=MagicMock(content="开放至十点。"))]),
                    ]
                    result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "几点闭馆？"}])
                    self.assertEqual(result.content, "开放至十点。")
                    self.assertTrue(result.fallback_used)

    def test_responses_rejects_partial_output(self) -> None:
        for status in ("incomplete", "cancelled", "in_progress", "queued"):
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, "responses_api_incomplete"):
                _extract_responses_output_text({"status": status, "output_text": "每日开放至"})
        self.assertEqual(_extract_responses_output_text({"status": "completed", "output_text": "十点"}), "十点")

    def test_chat_json_fails_over_from_502_or_invalid_json_to_fallback_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            calls: list[str] = []

            def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                calls.append(resolved.id)
                if resolved.id == "m_chat_1":
                    return "not valid json }"  # simulates gateway truncation!
                return '{"outcome": "answered", "answer": "ok"}'

            router = UnifiedModelRouter(reg, chat_caller=fake_chat)
            parsed, res = router.chat_json(
                SLOT_TIER2_RAG_CHAT,
                system_prompt="sys",
                user_prompt="hi",
            )
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(parsed["outcome"], "answered")
            self.assertEqual(res.model_id, "m_chat_2")
            self.assertTrue(res.fallback_used)
            self.assertEqual(len(res.attempts), 2)
            self.assertEqual(res.attempts[0]["error"], "llm_invalid_json")

    def test_decision_fails_over_from_systemone_502_to_openai_chat_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            trace: list[str] = []

            def fake_sys1(resolved, *, state, questions):
                trace.append(f"sys1:{resolved.id}")
                raise DecisionClientError("http_502", status_code=502)

            def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                trace.append(f"chat:{resolved.id}")
                self.assertTrue(json_mode)
                return '{"route": {"choice": "public_qa", "confidence": 0.92}, "preset_id": {"choice": "preset_opening_hours", "confidence": 0.88}}'

            router = UnifiedModelRouter(reg, chat_caller=fake_chat, systemone_caller=fake_sys1)
            answers, dur_ms = router.evaluate_decision(
                state={"question": "几点关门"},
                questions={
                    "route": {"type": "choice", "instructions": "路由", "criteria": {"public_qa": "问答", "unknown": "未知"}},
                    "preset_id": {"type": "choice", "instructions": "模板", "criteria": {"preset_opening_hours": "开馆时间", "none": "无"}},
                },
            )
            self.assertEqual(trace, ["sys1:m_sys1", "chat:m_chat_2"])
            self.assertEqual(answers["route"].choice, "public_qa")
            self.assertAlmostEqual(answers["route"].confidence or 0.0, 0.92)
            self.assertEqual(answers["preset_id"].choice, "preset_opening_hours")
            self.assertGreaterEqual(dur_ms, 0)

    def test_systemone_confidence_bounds_and_invalid_response_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            chat = MagicMock(return_value='{"route": "public_qa"}')
            router = UnifiedModelRouter(reg, chat_caller=chat)
            questions = {"route": {"type": "choice", "criteria": {"public_qa": "qa", "unknown": "unknown"}}}
            response = MagicMock()
            body = response.__enter__.return_value.read

            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", return_value=response):
                for raw, expected in (
                    ("unknown", None),
                    ({"choice": "unknown"}, None),
                    ({"choice": "unknown", "confidence": None}, None),
                    ({"choice": "unknown", "confidence": 0}, 0.0),
                    ({"choice": "unknown", "confidence": 1}, 1.0),
                ):
                    with self.subTest(raw=raw):
                        body.return_value = json.dumps({"answers": {"route": raw}}).encode()
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertEqual(answers["route"].choice, "unknown")
                        self.assertEqual(answers["route"].confidence, expected)
                chat.assert_not_called()

                for raw_answers in ({}, {"route": None}, {"route": "other"}, {"route": {"label": "other"}}):
                    with self.subTest(answers=raw_answers):
                        body.return_value = json.dumps({"answers": raw_answers}).encode()
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertEqual(answers["route"].choice, "public_qa")
                        self.assertEqual(answers["route"].protocol, "openai_chat")

                for bad in (-0.1, 2, 10**400, float("nan"), float("inf"), True, "0.9", "bad"):
                    with self.subTest(bad=bad):
                        route = {"choice": "unknown", "confidence": bad}
                        body.return_value = json.dumps({"answers": {"route": route}}).encode()
                        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                            answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertIn("reason=invalid_confidence", "\n".join(logs.output))
                        self.assertEqual(answers["route"].choice, "public_qa")
                        self.assertIsNone(answers["route"].confidence)
                        self.assertEqual(answers["route"].protocol, "openai_chat")

    def test_chat_decision_invalid_json_falls_back_and_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            reg.update_slots({
                SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_chat_1", "m_chat_2"]},
            })
            malformed_output = "private model output with no JSON"
            backup_output = '{"route": "public_qa"}'

            def systemone(resolved, *, state, questions):
                raise DecisionClientError("http_401", status_code=401)

            def chat(resolved, *_args, **_kwargs):
                return malformed_output if resolved.id == "m_chat_1" else backup_output

            router = UnifiedModelRouter(reg, systemone_caller=systemone, chat_caller=chat)
            questions = {"route": {"type": "choice", "criteria": {"public_qa": "qa"}}}
            with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                answers, _ = router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(answers["route"].choice, "public_qa")
            report = "\n".join(logs.output)
            self.assertIn("reason=llm_invalid_json", report)
            self.assertNotIn(malformed_output, report)

            for bad in (-0.1, 1.5, 10**400, True, None, [], "", "bad", "NaN", "inf"):
                with self.subTest(confidence=bad):
                    malformed_output = json.dumps({"route": {"choice": "public_qa", "confidence": bad}})
                    with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                    self.assertIn("reason=llm_invalid_decision", "\n".join(logs.output))
                    self.assertEqual(answers["route"].choice, "public_qa")
                    self.assertIsNone(answers["route"].confidence)

            malformed_output = "private model output with no JSON"
            backup_output = "private backup output without JSON"
            with self.assertRaises(DecisionClientError) as ctx:
                router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(ctx.exception.reason_code, "llm_invalid_json")

            backup_output = '{"route": "invalid_route"}'
            with self.assertRaises(DecisionClientError) as ctx:
                router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(ctx.exception.reason_code, "llm_invalid_decision")

    def test_chat_raises_model_router_error_when_all_candidates_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)

            def always_fail(resolved, messages, *, json_mode, temperature, timeout_seconds):
                raise TimeoutError("timed out")

            router = UnifiedModelRouter(reg, chat_caller=always_fail)
            with self.assertRaises(ModelRouterError) as ctx:
                router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(ctx.exception.code, "timeout")
            self.assertEqual(len(ctx.exception.attempts), 2)

    def test_probe_model_handles_systemone_and_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            router = UnifiedModelRouter(
                reg,
                chat_caller=lambda *a, **kw: "ok",
                systemone_caller=lambda *a, **kw: ({"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 123),
            )
            p_sys1 = router.probe_model("m_sys1")
            self.assertTrue(p_sys1["ok"])
            self.assertEqual(p_sys1["duration_ms"], 123)
            p_chat = router.probe_model("m_chat_2")
            self.assertTrue(p_chat["ok"])
            self.assertEqual(p_chat["preview"], "ok")

    def test_param_compat_error_temperature_fallback_empty_content_and_httpx_no_redirect(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        # Tightened _is_param_compatibility_error checks BOTH status/TypeError AND param keyword
        self.assertFalse(_is_param_compatibility_error(_StatusErr("context_length_exceeded", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("Unsupported model: foo-1", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("max_tokens must be <= 4096", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("thinking internal crash", 500)))
        self.assertFalse(_is_param_compatibility_error(TypeError("'NoneType' object is not subscriptable")))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("Unsupported parameter: temperature", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("unknown parameter response_format", 422)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("该模型不支持 json_object 模式", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("当前模型不支持推理参数", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("JSON mode is not supported for this model", 400)))
        self.assertTrue(_is_param_compatibility_error(TypeError("unexpected keyword argument 'reasoning_effort'")))

        # _default_openai_chat_caller strips temperature on 400 mentioning temperature, passes follow_redirects=False, closes client
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            resolved = reg.resolve_model("m_chat_2")
            assert resolved is not None

            seen_kwargs: list[dict] = []
            captured_http_clients: list[object] = []

            class _FakeCompletions:
                def create(self, **kwargs):
                    seen_kwargs.append(dict(kwargs))
                    if "temperature" in kwargs:
                        raise _StatusErr("Unsupported value: 'temperature' does not support 0.1", 400)
                    msg = MagicMock(content='{"ok": true}')
                    return MagicMock(choices=[MagicMock(message=msg)])

            fake_client = MagicMock()
            fake_client.chat.completions = _FakeCompletions()

            def _fake_openai(**kwargs):
                captured_http_clients.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                out = _default_openai_chat_caller(
                    resolved,
                    [{"role": "user", "content": "hi"}],
                    json_mode=True,
                    temperature=0.1,
                    timeout_seconds=5.0,
                )
            self.assertEqual(out, '{"ok": true}')
            self.assertEqual(len(seen_kwargs), 2)
            self.assertIn("temperature", seen_kwargs[0])
            self.assertNotIn("temperature", seen_kwargs[1])
            # Preserved response_format and reasoning_effort when only temperature was rejected!
            self.assertIn("response_format", seen_kwargs[1])
            self.assertIn("reasoning_effort", seen_kwargs[1])
            self.assertEqual(len(captured_http_clients), 1)
            hc = captured_http_clients[0]
            self.assertFalse(hc.follow_redirects)
            self.assertTrue(hc.is_closed)
            fake_client.close.assert_called_once()

            # Blank / whitespace content raises RuntimeError("empty_content") and closes http_client
            blank_client = MagicMock()
            blank_client.chat.completions.create.return_value = MagicMock(
                choices=[MagicMock(message=MagicMock(content="   \n\t  "))]
            )
            blank_hcs: list[object] = []

            def _fake_openai_blank(**kwargs):
                blank_hcs.append(kwargs["http_client"])
                return blank_client

            with patch("openai.OpenAI", side_effect=_fake_openai_blank):
                with self.assertRaisesRegex(RuntimeError, "empty_content"):
                    _default_openai_chat_caller(
                        resolved,
                        [{"role": "user", "content": "hi"}],
                        json_mode=False,
                        temperature=None,
                        timeout_seconds=5.0,
                    )
            self.assertTrue(blank_hcs[0].is_closed)
            blank_client.close.assert_called_once()

            # chat_text fails over on whitespace content and no longer accepts model_id_override
            self.assertNotIn("model_id_override", inspect.signature(UnifiedModelRouter.chat_text).parameters)
            calls: list[str] = []

            def _blank_then_ok(res, msgs, *, json_mode, temperature, timeout_seconds):
                calls.append(res.id)
                return "   " if res.id == "m_chat_1" else "valid reply"

            router = UnifiedModelRouter(reg, chat_caller=_blank_then_ok)
            result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(result.content, "valid reply")
            self.assertTrue(result.fallback_used)

if __name__ == "__main__":
    unittest.main()
