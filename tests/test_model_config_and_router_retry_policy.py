from __future__ import annotations

from email.utils import formatdate
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.llm_client import ModelRouterError, UnifiedModelRouter
from support_backend.model_config import SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT, ModelRegistry

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouterRetryPolicy(_TestUnifiedModelRouterSupport):
    def test_transient_429_backoff_respects_retry_after_and_non_retryable_fails_fast(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int, retry_after: str | None = None) -> None:
                super().__init__(msg)
                self.status_code = status_code
                self.response = MagicMock(headers={"Retry-After": retry_after} if retry_after else {})

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p1",
                name="P1",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-p1-1234",
                max_concurrency=1,
            )
            reg.upsert_provider(
                provider_id="s1",
                name="S1",
                protocol="systemone",
                base_url="https://sys1.example.com",
                api_key="sk-s1-1234",
                max_concurrency=1,
            )
            reg.upsert_model({"id": "m_chat", "provider_id": "p1", "model_name": "deepseek-chat", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_dec", "provider_id": "s1", "model_name": "decision-model-preview", "capabilities": ["decision"], "reasoning_style": "none"})
            reg.update_slots(
                {
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat", "fallbacks": []},
                    SLOT_TIER1_DECISION: {"primary": "m_dec", "fallbacks": []},
                }
            )

            # 1) Chat 429 with Retry-After=3.2 sleeps 3.2s and recovers on retry
            chat_calls = {"n": 0}
            chat_sleeps: list[float] = []

            def flaky_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                chat_calls["n"] += 1
                if chat_calls["n"] == 1:
                    raise _StatusErr("rate limited", 429, retry_after="3.2")
                return "recovered"

            router = UnifiedModelRouter(
                reg,
                chat_caller=flaky_chat,
                transient_retries=1,
                backoff_base_seconds=1.0,
                backoff_max_seconds=6.0,
                sleep_fn=chat_sleeps.append,
            )
            res = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(res.content, "recovered")
            self.assertEqual(chat_sleeps, [3.2])

            # 2) Decision 429 with Retry-After=9.0 is clamped to 4.0s and recovers on retry
            dec_calls = {"n": 0}
            dec_sleeps: list[float] = []

            def flaky_dec(resolved, *, state, questions):
                dec_calls["n"] += 1
                if dec_calls["n"] == 1:
                    raise DecisionClientError("http_429", status_code=429, retry_after=9.0)
                return {"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 120

            router_dec = UnifiedModelRouter(
                reg,
                systemone_caller=flaky_dec,
                transient_retries=1,
                backoff_base_seconds=1.0,
                backoff_max_seconds=6.0,
                sleep_fn=dec_sleeps.append,
            )
            ans, _dur = router_dec.evaluate_decision(
                state={"question": "hi"},
                questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
            )
            self.assertEqual(ans["route"].choice, "public_qa")
            self.assertEqual(dec_sleeps, [4.0])

            # 3) Non-retryable 401 fails immediately with 0 sleeps
            auth_sleeps: list[float] = []

            def auth_fail(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                raise _StatusErr("invalid key", 401)

            router_401 = UnifiedModelRouter(
                reg,
                chat_caller=auth_fail,
                transient_retries=2,
                sleep_fn=auth_sleeps.append,
            )
            with self.assertRaises(ModelRouterError) as ctx_401:
                router_401.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(ctx_401.exception.code, "http_401")
            self.assertEqual(auth_sleeps, [])

    def test_retry_after_http_date_respects_backoff_cap(self) -> None:
        import httpx
        from openai import RateLimitError

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp, patch("support_backend.decision_client.time.time", return_value=now):
            reg = self._make_registry(tmp)
            reg.update_slots({
                SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": []},
            })
            for header, delay in (
                (formatdate(now + 3, usegmt=True), 3.0),
                (formatdate(now - 1, usegmt=True), 1.5),
                ("not a date", 1.5),
            ):
                with self.subTest(retry_after=header):
                    sleeps: list[float] = []
                    response = httpx.Response(
                        429, headers={"retry-after": header},
                        request=httpx.Request("POST", "https://primary.example.com/v1/chat/completions"),
                    )
                    limited = RateLimitError("rate limited", response=response, body=None)
                    router = UnifiedModelRouter(
                        reg, chat_caller=MagicMock(side_effect=[limited, "recovered"]), sleep_fn=sleeps.append,
                    )
                    result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                    self.assertEqual(result.content, "recovered")
                    self.assertEqual(sleeps, [delay])

            limited = HTTPError(
                "https://sys1.example.com/v1/systemone", 429, "rate limited",
                {"Retry-After": formatdate(now + 9, usegmt=True)}, None,
            )
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"answers": {"route": {"choice": "public_qa"}}}'
            sleeps = []
            router = UnifiedModelRouter(reg, sleep_fn=sleeps.append)
            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=[limited, response]):
                answers, _ = router.evaluate_decision(
                    state={}, questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(answers["route"].choice, "public_qa")
            self.assertEqual(sleeps, [4.0])

if __name__ == "__main__":
    unittest.main()
