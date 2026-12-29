from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.llm_client import (
    ModelRouterError,
    UnifiedModelRouter,
    _DynamicConcurrencyGate,
)
from support_backend.model_config import (
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
)

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouterQueueAndProbe(_TestUnifiedModelRouterSupport):
    def test_concurrency_queue_rejects_excess_and_preserves_waiter(self) -> None:
        gate = _DynamicConcurrencyGate()
        queued = threading.Event()
        wait = gate._cond.wait

        def signal_wait(timeout):
            queued.set()
            return wait(timeout)

        def call(key: str) -> str:
            with gate.slot(key, 1):
                return key

        with (
            patch("support_backend.llm_client._PROVIDER_MAX_WAITERS", 1, create=True),
            patch.object(gate._cond, "wait", side_effect=signal_wait),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            with gate.slot("busy", 1):
                waiting = pool.submit(call, "busy")
                self.assertTrue(queued.wait(timeout=1))
                with self.assertRaisesRegex(RuntimeError, "^provider_queue_full$"):
                    pool.submit(call, "busy").result(timeout=1)
                self.assertEqual(pool.submit(call, "other").result(timeout=1), "other")
            self.assertEqual(waiting.result(timeout=1), "busy")

    def test_concurrency_queue_timeout_uses_slot_fallbacks_and_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            for model_id, provider_id in (("embed_primary", "primary_gw"), ("embed_backup", "backup_gw")):
                reg.upsert_model({
                    "id": model_id,
                    "provider_id": provider_id,
                    "model_name": "bge-m3",
                    "capabilities": ["embedding"],
                })
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "embed_primary", "fallbacks": ["embed_backup"]}})
            sleeps: list[float] = []
            caller = MagicMock(return_value=({"route": DecisionAnswer(choice="other")}, 1))
            router = UnifiedModelRouter(
                reg,
                chat_caller=lambda resolved, *_a, **_kw: (
                    '{"route": {"choice": "public_qa"}}' if resolved.id == "m_chat_2" else "primary"
                ),
                embedding_caller=lambda resolved, *_a, **_kw: [[1.0 if resolved.id == "embed_backup" else 0.0]],
                systemone_caller=caller,
                sleep_fn=sleeps.append,
            )
            messages = [{"role": "user", "content": "hi"}]

            def decide():
                return router.evaluate_decision(
                    state={"question": "hi"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa", "other": "other"}}},
                )

            with (
                patch("support_backend.llm_client._PROVIDER_QUEUE_TIMEOUT_SECONDS", 0.01, create=True),
                ThreadPoolExecutor(max_workers=1) as pool,
                ExitStack() as occupied,
            ):
                for model_id in ("m_chat_1", "m_sys1"):
                    resolved = reg.resolve_model(model_id)
                    assert resolved is not None
                    key, cap = router._effective_concurrency_limit(resolved)
                    for _ in range(cap):
                        occupied.enter_context(router._concurrency_gate.slot(key, cap))

                chat = pool.submit(router.chat_text, SLOT_TIER2_RAG_CHAT, messages).result(timeout=1)
                self.assertEqual(chat.model_id, "m_chat_2")
                self.assertEqual(chat.attempts[0]["error"], "provider_queue_timeout")
                answers, _ = pool.submit(decide).result(timeout=1)
                self.assertEqual(answers["route"].choice, "public_qa")
                vectors = pool.submit(router.embed_texts, SLOT_RAG_EMBEDDING, ["hi"]).result(timeout=1)
                self.assertEqual(vectors, [[1.0]])
                probe = pool.submit(router.probe_model, "m_chat_1").result(timeout=1)
                self.assertFalse(probe["ok"])
                self.assertEqual(probe["code"], "provider_queue_timeout")

                reg.update_slots({
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": []},
                    SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": []},
                })
                with self.assertRaises(ModelRouterError) as chat_error:
                    pool.submit(router.chat_text, SLOT_TIER2_RAG_CHAT, messages).result(timeout=1)
                self.assertEqual(chat_error.exception.code, "provider_queue_timeout")
                with self.assertRaises(DecisionClientError) as decision_error:
                    pool.submit(decide).result(timeout=1)
                self.assertEqual(decision_error.exception.reason_code, "provider_queue_timeout")
                caller.assert_not_called()
                self.assertEqual(sleeps, [])

            self.assertEqual(router.chat_text(SLOT_TIER2_RAG_CHAT, messages).content, "primary")

    def test_dynamic_concurrency_gate_fifo_dynamic_increase_abort_and_shared_min_cap(self) -> None:
        import time as _time

        gate = _DynamicConcurrencyGate()

        # 1) Strict FIFO waiter ordering
        holder_acquired = threading.Event()
        holder_release = threading.Event()
        order: list[int] = []

        def hold_first() -> None:
            with gate.slot("k_fifo", 1):
                holder_acquired.set()
                holder_release.wait(timeout=2.0)

        t0 = threading.Thread(target=hold_first)
        t0.start()
        self.assertTrue(holder_acquired.wait(timeout=2.0))

        waiters: list[threading.Thread] = []
        for idx in (1, 2, 3):
            def _waiter(i: int = idx) -> None:
                with gate.slot("k_fifo", 1):
                    order.append(i)

            t = threading.Thread(target=_waiter)
            t.start()
            waiters.append(t)
            # Wait until this waiter's token is enqueued in FIFO queue
            deadline = _time.monotonic() + 2.0
            while len(gate._waiters.get("k_fifo", ())) < idx and _time.monotonic() < deadline:
                _time.sleep(0.002)
            self.assertEqual(len(gate._waiters.get("k_fifo", ())), idx)

        holder_release.set()
        t0.join(timeout=2.0)
        for t in waiters:
            t.join(timeout=2.0)
        self.assertEqual(order, [1, 2, 3])
        self.assertEqual(gate._in_flight, {})
        self.assertEqual(gate._waiters, {})
        self.assertEqual(gate._limits, {})

        # 2) Dynamic limit increase wakes queued waiters immediately in FIFO order
        h_in = threading.Event()
        h_out = threading.Event()
        w1_in = threading.Event()
        w2_in = threading.Event()
        dyn_order: list[str] = []

        def hold_one() -> None:
            with gate.slot("k_dyn", 1):
                h_in.set()
                h_out.wait(timeout=2.0)

        th = threading.Thread(target=hold_one)
        th.start()
        self.assertTrue(h_in.wait(timeout=2.0))

        def wait_cap1() -> None:
            with gate.slot("k_dyn", 1):
                dyn_order.append("w1")
                w1_in.set()
                h_out.wait(timeout=2.0)

        tw1 = threading.Thread(target=wait_cap1)
        tw1.start()
        deadline = _time.monotonic() + 2.0
        while len(gate._waiters.get("k_dyn", ())) < 1 and _time.monotonic() < deadline:
            _time.sleep(0.002)

        def raise_to_3() -> None:
            with gate.slot("k_dyn", 3):
                dyn_order.append("w2")
                w2_in.set()
                h_out.wait(timeout=2.0)

        tw2 = threading.Thread(target=raise_to_3)
        tw2.start()
        # Both w1 and w2 must acquire while th is still holding its slot!
        self.assertTrue(w1_in.wait(timeout=2.0))
        self.assertTrue(w2_in.wait(timeout=2.0))
        self.assertEqual(dyn_order, ["w1", "w2"])
        h_out.set()
        for t in (th, tw1, tw2):
            t.join(timeout=2.0)
        self.assertEqual(gate._in_flight, {})
        self.assertEqual(gate._waiters, {})
        self.assertEqual(gate._limits, {})

        # 3) Interrupted waiter cleans up its token and unblocks next waiter
        abort_gate = _DynamicConcurrencyGate()
        aborted = threading.Event()
        a_in = threading.Event()
        a_out = threading.Event()
        orig_wait = abort_gate._cond.wait

        def interrupting_wait(*args, **kwargs):
            if not aborted.is_set():
                aborted.set()
                raise KeyboardInterrupt("simulated interrupt")
            return orig_wait(*args, **kwargs)

        def hold_abort() -> None:
            with abort_gate.slot("k_abort", 1):
                a_in.set()
                a_out.wait(timeout=2.0)

        ta = threading.Thread(target=hold_abort)
        ta.start()
        self.assertTrue(a_in.wait(timeout=2.0))
        with patch.object(abort_gate._cond, "wait", side_effect=interrupting_wait):
            with self.assertRaises(KeyboardInterrupt):
                with abort_gate.slot("k_abort", 1):
                    pass
        self.assertNotIn("k_abort", abort_gate._waiters)
        a_out.set()
        ta.join(timeout=2.0)
        self.assertEqual(abort_gate._in_flight, {})
        self.assertEqual(abort_gate._limits, {})

        # 4) Shared-key min cap across enabled sibling providers (ignoring disabled siblings)
        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_high",
                name="Shared High",
                protocol="openai_chat",
                base_url="https://same-gw.example.com/v1",
                api_key="sk-same-secret-1111",
                max_concurrency=4,
                enabled=True,
            )
            reg.upsert_provider(
                provider_id="p_low",
                name="Shared Low",
                protocol="openai_chat",
                base_url="https://same-gw.example.com/v2",
                api_key="sk-same-secret-1111",
                max_concurrency=1,
                enabled=True,
            )
            reg.upsert_provider(
                provider_id="p_disabled_other",
                name="Disabled Sibling",
                protocol="openai_chat",
                base_url="https://other-gw.example.com/v1",
                api_key="sk-other-secret-2222",
                max_concurrency=1,
                enabled=False,
            )
            reg.upsert_provider(
                provider_id="p_enabled_other",
                name="Enabled Other",
                protocol="openai_chat",
                base_url="https://other-gw.example.com/v2",
                api_key="sk-other-secret-2222",
                max_concurrency=3,
                enabled=True,
            )
            reg.upsert_model({"id": "m_high", "provider_id": "p_high", "model_name": "gpt-4o", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_low", "provider_id": "p_low", "model_name": "gpt-4o-mini", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_other", "provider_id": "p_enabled_other", "model_name": "gpt-4o", "capabilities": ["chat"]})
            reg.update_slots({SLOT_TIER2_RAG_CHAT: {"primary": "m_high", "fallbacks": []}})

            router = UnifiedModelRouter(reg)
            rm_high = reg.resolve_model("m_high")
            rm_low = reg.resolve_model("m_low")
            rm_other = reg.resolve_model("m_other")
            assert rm_high is not None and rm_low is not None and rm_other is not None

            k_h, cap_h = router._effective_concurrency_limit(rm_high)
            k_l, cap_l = router._effective_concurrency_limit(rm_low)
            self.assertEqual(k_h, k_l)
            self.assertEqual(cap_h, 1)
            self.assertEqual(cap_l, 1)

            # Disabled sibling cap=1 does not clamp enabled sibling cap=3
            _, cap_o = router._effective_concurrency_limit(rm_other)
            self.assertEqual(cap_o, 3)

            # Concurrent calls through p_high (max_concurrency=4) obey shared min cap=1 from p_low!
            ctr_lock = threading.Lock()
            ctr = {"active": 0, "peak": 0}

            def slow_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                with ctr_lock:
                    ctr["active"] += 1
                    ctr["peak"] = max(ctr["peak"], ctr["active"])
                _time.sleep(0.03)
                with ctr_lock:
                    ctr["active"] -= 1
                return "ok"

            router_shared = UnifiedModelRouter(reg, chat_caller=slow_chat)
            ts = [
                threading.Thread(
                    target=lambda: router_shared.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                )
                for _ in range(4)
            ]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=3.0)
            self.assertEqual(ctr["peak"], 1)

    def test_probe_model_validates_embeddings_and_enforces_concurrency_gate(self) -> None:
        import time as _time

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_shared",
                name="Shared",
                protocol="openai_chat",
                base_url="https://probe-gw.example.com/v1",
                api_key="sk-probe-1234",
                max_concurrency=1,
            )
            reg.upsert_provider(
                provider_id="p_sys1",
                name="Sys1 Shared",
                protocol="systemone",
                base_url="https://probe-gw.example.com",
                api_key="sk-probe-1234",
                max_concurrency=1,
            )
            reg.upsert_model({"id": "m_emb", "provider_id": "p_shared", "model_name": "bge-m3", "capabilities": ["embedding"]})
            reg.upsert_model({"id": "m_chat", "provider_id": "p_shared", "model_name": "deepseek-chat", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_sys1", "provider_id": "p_sys1", "model_name": "decision-model-preview", "capabilities": ["decision"]})

            # 1) Malformed embedding vectors MUST fail probe_model (ok=False)
            for bad_payload in (
                [["not", "floats"]],
                [[None, None]],
                [[float("nan"), 1.0]],
                [[True, False]],
                [[]],
                [],
            ):
                bad_router = UnifiedModelRouter(
                    reg,
                    embedding_caller=lambda *_a, _p=bad_payload, **_kw: _p,
                )
                res = bad_router.probe_model("m_emb")
                self.assertFalse(res["ok"], msg=f"probe_model accepted malformed vector {bad_payload!r}")

            # 2) Valid embedding vector succeeds via self._embedding_caller
            ok_router = UnifiedModelRouter(
                reg,
                embedding_caller=lambda *_a, **_kw: [[0.1, 0.2, 0.3]],
            )
            ok_res = ok_router.probe_model("m_emb")
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["preview"], "dim=3")

            # 3) All 3 probe_model branches (systemone, embedding, chat) share the concurrency gate cap=1
            ctr_lock = threading.Lock()
            ctr = {"active": 0, "peak": 0}

            def _track_call(fn):
                with ctr_lock:
                    ctr["active"] += 1
                    ctr["peak"] = max(ctr["peak"], ctr["active"])
                _time.sleep(0.03)
                try:
                    return fn()
                finally:
                    with ctr_lock:
                        ctr["active"] -= 1

            gated_router = UnifiedModelRouter(
                reg,
                chat_caller=lambda *_a, **_kw: _track_call(lambda: "ok"),
                embedding_caller=lambda *_a, **_kw: _track_call(lambda: [[0.5, 0.5]]),
                systemone_caller=lambda *_a, **_kw: _track_call(
                    lambda: ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 30)
                ),
            )
            results: list[dict] = []
            res_lock = threading.Lock()

            def _run_probe(mid: str) -> None:
                out = gated_router.probe_model(mid)
                with res_lock:
                    results.append(out)

            threads = [
                threading.Thread(target=_run_probe, args=(mid,))
                for mid in ("m_sys1", "m_emb", "m_chat", "m_emb")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            self.assertEqual(len(results), 4)
            self.assertTrue(all(r["ok"] for r in results))
            self.assertEqual(ctr["peak"], 1)

if __name__ == "__main__":
    unittest.main()
