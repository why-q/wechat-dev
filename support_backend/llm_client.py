"""Step 7 M1: Unified OpenAI SDK model router with ordered fallback chains, reasoning_effort, and SystemOne->Chat decision fallback."""

from __future__ import annotations

from collections import deque
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from .decision_client import DecisionAnswer, DecisionClientError, SystemOneClient, _parse_retry_after_header
from .model_config import (
    CHAT_COMPATIBLE_PROTOCOLS,
    DEFAULT_PROVIDER_MAX_CONCURRENCY,
    PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    VALID_PROTOCOLS,
    ModelRegistry,
    ResolvedModel,
    normalize_openai_base_url,
)
from .prompts import render_prompt_placeholders
from .runtime_logs import log_debug, log_error, log_info, log_warning
from .shared import build_ssrf_safe_httpx_client, extract_json_object, normalized_url_origin

_LOGGER = logging.getLogger("uvicorn.error")

RETRYABLE_TRANSIENT_CODES = frozenset({"http_429", "http_502", "http_503", "http_504"})
DEFAULT_TRANSIENT_RETRIES = 1
DEFAULT_BACKOFF_BASE_SECONDS = 1.5
DEFAULT_BACKOFF_MAX_SECONDS = 6.0
_PROVIDER_QUEUE_TIMEOUT_SECONDS = 2.0
_PROVIDER_MAX_WAITERS = 8


def _is_network_retryable_code(code: str) -> bool:
    return code == "timeout" or code.startswith("transport_") or code in {"APIConnectionError", "APITimeoutError"}


def _parse_retry_after_seconds(exc: BaseException) -> float | None:
    """Get the Retry-After delay from a decision error or an SDK response."""
    if isinstance(exc, DecisionClientError):
        val = exc.retry_after
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0:
            return float(val)
        return None
    return _parse_retry_after_header(getattr(getattr(exc, "response", None), "headers", None))


def _compute_backoff_delay(
    retry_round: int,
    *,
    base_seconds: float,
    max_seconds: float,
    retry_after: float | None = None,
) -> float:
    exp_delay = max(0.0, float(base_seconds)) * (2 ** max(0, int(retry_round)))
    desired = max(exp_delay, float(retry_after or 0.0))
    return min(max(0.0, float(max_seconds)), desired)


def _provider_concurrency_key(provider: Any) -> str:
    """Compute shared concurrency key for a provider's upstream origin and API key."""
    origin = normalized_url_origin(provider.base_url) or provider.id
    key_hash = hashlib.sha256(provider.api_key.encode("utf-8")).hexdigest()[:16]
    return f"{origin}#{key_hash}"


def _endpoint_concurrency_key(resolved: ResolvedModel) -> str:
    """Share concurrency cap across providers pointing at the same upstream origin and API key."""
    return _provider_concurrency_key(resolved.provider)


class _ProviderQueueError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _DynamicConcurrencyGate:
    """Thread-safe FIFO per-endpoint concurrency gate that respects hot-reloaded provider caps."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._in_flight: dict[str, int] = {}
        self._limits: dict[str, int] = {}
        self._waiters: dict[str, deque[object]] = {}

    @contextmanager
    def slot(self, key: str, limit: int, *, wait_seconds: float = _PROVIDER_QUEUE_TIMEOUT_SECONDS) -> Iterator[None]:
        cap = max(1, int(limit or DEFAULT_PROVIDER_MAX_CONCURRENCY))
        with self._cond:
            prev_cap = self._limits.get(key)
            self._limits[key] = cap
            if prev_cap is not None and cap > prev_cap:
                self._cond.notify_all()
            queue = self._waiters.get(key)
            if queue or self._in_flight.get(key, 0) >= cap:
                if queue is None:
                    queue = self._waiters[key] = deque()
                elif len(queue) >= _PROVIDER_MAX_WAITERS:
                    raise _ProviderQueueError("provider_queue_full")
                deadline = time.monotonic() + wait_seconds
                token = object()
                queue.append(token)
                try:
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise _ProviderQueueError("provider_queue_timeout")
                        if queue[0] is token and self._in_flight.get(key, 0) < self._limits[key]:
                            break
                        self._cond.wait(remaining)
                except BaseException:
                    queue.remove(token)
                    if not queue:
                        del self._waiters[key]
                        if key not in self._in_flight:
                            del self._limits[key]
                    self._cond.notify_all()
                    raise
                queue.popleft()
                if not queue:
                    del self._waiters[key]
            self._in_flight[key] = self._in_flight.get(key, 0) + 1
            if queue and self._in_flight[key] < self._limits[key]:
                self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                rem = self._in_flight.get(key, 1) - 1
                if rem <= 0:
                    self._in_flight.pop(key, None)
                    if not self._waiters.get(key):
                        self._limits.pop(key, None)
                else:
                    self._in_flight[key] = rem
                self._cond.notify_all()


class ModelRouterError(RuntimeError):
    """Safe error raised when every model in a slot's primary+fallback chain fails."""

    def __init__(self, code: str, message: str, *, attempts: Sequence[Mapping[str, Any]] = ()) -> None:
        self.code = code
        self.message = message
        self.attempts = tuple(dict(a) for a in attempts)
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True, slots=True)
class ChatCallResult:
    content: str
    model_id: str
    provider_id: str
    model_name: str
    duration_ms: int
    attempts: tuple[dict[str, Any], ...] = ()
    fallback_used: bool = False


def build_reasoning_kwargs(resolved: ResolvedModel) -> dict[str, Any]:
    """Translate (reasoning_effort, reasoning_style) into OpenAI SDK completion/responses kwargs."""
    effort = (resolved.model.reasoning_effort or "default").strip().lower()
    style = (resolved.model.reasoning_style or "openai_reasoning_effort").strip().lower()
    if effort == "default" or style == "none":
        return {}
    is_responses = resolved.protocol == PROTOCOL_OPENAI_RESPONSES
    if style == "openai_reasoning_effort":
        if effort in {"none", "low", "medium", "high"}:
            return {"reasoning": {"effort": effort}} if is_responses else {"reasoning_effort": effort}
        return {}
    if style == "deepseek_thinking":
        if effort == "none":
            return {
                "extra_body": {
                    "thinking": {"type": "disabled"},
                    "enable_thinking": False,
                }
            }
        if is_responses:
            return {
                "reasoning": {"effort": effort},
                "extra_body": {
                    "thinking": {"type": "enabled"},
                    "enable_thinking": True,
                },
            }
        return {
            "extra_body": {
                "thinking": {"type": "enabled"},
                "enable_thinking": True,
                "reasoning_effort": effort,
            }
        }
    return {}


_PARAM_COMPAT_KEYWORDS = (
    "reasoning_effort",
    "reasoning",
    "enable_thinking",
    "thinking",
    "response_format",
    "text.format",
    "json_object",
    "json mode",
    "extra_body",
    "temperature",
    "unknown parameter",
    "unrecognized",
    "unexpected keyword",
    "extra_forbidden",
    "unsupported parameter",
    "unsupported value",
    "unsupported_parameter",
    "unsupported_value",
    "not supported",
    "does not support",
    "不支持",
)


def _is_param_compatibility_error(exc: BaseException) -> bool:
    """Return True only when a TypeError or HTTP 400/422 explicitly signals an unsupported parameter."""
    status = getattr(exc, "status_code", None)
    if not (isinstance(exc, TypeError) or status in (400, 422)):
        return False
    text = str(exc).lower()
    return any(tok in text for tok in _PARAM_COMPAT_KEYWORDS)


def _safe_exc_code(exc: BaseException) -> str:
    if isinstance(exc, _ProviderQueueError):
        return exc.code
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return f"http_{status}"
    name = type(exc).__name__
    low = f"{name} {exc}".lower()
    if "timeout" in low or "timed out" in low:
        return "timeout"
    return name


@contextmanager
def _open_openai_client(
    resolved: ResolvedModel,
    timeout_seconds: float,
    *,
    allow_private: bool | None = None,
) -> Iterator[Any]:
    """Build a non-redirecting SSRF-safe OpenAI SDK client and guarantee both SDK and httpx pools close."""
    from openai import OpenAI

    with build_ssrf_safe_httpx_client(
        timeout=timeout_seconds,
        allow_private=allow_private,
    ) as http_client:
        client = OpenAI(
            api_key=resolved.provider.api_key,
            base_url=normalize_openai_base_url(resolved.provider.base_url, resolved.protocol),
            timeout=timeout_seconds,
            max_retries=0,
            http_client=http_client,
        )
        try:
            yield client
        finally:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()


def _build_compat_variants(
    base_kwargs: Mapping[str, Any],
    reasoning_kwargs: Mapping[str, Any],
    json_kwargs: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build progressive parameter-degradation variants: full -> drop reasoning -> drop json -> bare."""
    variants: list[dict[str, Any]] = []
    if reasoning_kwargs and json_kwargs:
        variants.append({**base_kwargs, **reasoning_kwargs, **json_kwargs})
        variants.append({**base_kwargs, **json_kwargs})
        variants.append({**base_kwargs, **reasoning_kwargs})
        variants.append(dict(base_kwargs))
    elif reasoning_kwargs:
        variants.append({**base_kwargs, **reasoning_kwargs})
        variants.append(dict(base_kwargs))
    elif json_kwargs:
        variants.append({**base_kwargs, **json_kwargs})
        variants.append(dict(base_kwargs))
    else:
        variants.append(dict(base_kwargs))
    return variants


def _call_with_compat_fallback(
    candidate_variants: list[dict[str, Any]],
    call_fn: Callable[[dict[str, Any]], str],
) -> str:
    """Retry on 400/422 param-compatibility rejections, stripping temperature first if complained about."""
    last_exc: BaseException | None = None
    idx = 0
    while idx < len(candidate_variants):
        kwargs = candidate_variants[idx]
        try:
            return call_fn(kwargs)
        except Exception as exc:
            last_exc = exc
            if _is_param_compatibility_error(exc):
                if "temperature" in str(exc).lower() and "temperature" in kwargs:
                    for j in range(idx, len(candidate_variants)):
                        candidate_variants[j] = {
                            k: v for k, v in candidate_variants[j].items() if k != "temperature"
                        }
                    continue
                if idx + 1 < len(candidate_variants):
                    idx += 1
                    continue
            raise
    assert last_exc is not None
    raise last_exc


def _has_responses_error(err: Any) -> bool:
    """Return True when a Responses API `error` field carries a concrete error payload."""
    if not err:
        return False
    if isinstance(err, Mapping):
        return bool(err)
    if isinstance(err, str):
        return bool(err.strip())
    return isinstance(getattr(err, "code", None), str) or isinstance(getattr(err, "message", None), str)


def _extract_responses_output_text(resp: Any) -> str:
    """Extract assistant text from an OpenAI Responses SDK object or JSON dict, skipping reasoning blocks."""
    def _field(obj: Any, key: str) -> Any:
        return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)

    if _has_responses_error(_field(resp, "error")):
        raise RuntimeError("responses_api_error")
    status = _field(resp, "status")
    if isinstance(status, str):
        status = status.strip().lower()
        if status == "failed":
            raise RuntimeError("responses_api_failed")
        if status in {"incomplete", "cancelled", "in_progress", "queued"}:
            raise RuntimeError("responses_api_incomplete")

    # Walk `output` before reading SDK `resp.output_text`: openai's property crashes with TypeError
    # when a proxy omits `output` or returns a message with `content: null`.
    texts: list[str] = []
    output_items = _field(resp, "output")
    if isinstance(output_items, Sequence) and not isinstance(output_items, (str, bytes)):
        for item in output_items:
            item_type = _field(item, "type")
            if item_type == "message" or item_type is None:
                content = _field(item, "content")
                if isinstance(content, str):
                    if content:
                        texts.append(content)
                elif isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
                    for part in content:
                        if _field(part, "type") in {"output_text", "text", None}:
                            txt = _field(part, "text")
                            if isinstance(txt, str) and txt:
                                texts.append(txt)
            elif item_type in {"output_text", "text"}:
                txt = _field(item, "text")
                if isinstance(txt, str) and txt:
                    texts.append(txt)

    joined = "".join(texts)
    if joined.strip():
        return joined

    try:
        raw_out_text = _field(resp, "output_text")
    except (AttributeError, TypeError):
        raw_out_text = None
    if isinstance(raw_out_text, str) and raw_out_text.strip():
        return raw_out_text
    raise RuntimeError("empty_content")


def _default_openai_responses_caller(
    resolved: ResolvedModel,
    messages: Sequence[Mapping[str, str]],
    *,
    json_mode: bool,
    temperature: float | None,
    timeout_seconds: float,
    allow_private: bool | None = None,
) -> str:
    """Invoke an OpenAI Responses API endpoint (`POST /responses`) using the official `openai` Python SDK."""
    # Keep system/developer turns inside `input` (valid EasyInputMessageParam) so OpenAI's json_object
    # validator always sees "json" in input messages instead of rejecting with 400.
    base_kwargs: dict[str, Any] = {
        "model": resolved.model.model_name,
        "input": [
            {"role": str(m.get("role") or "user").strip().lower() or "user", "content": str(m.get("content") or "")}
            for m in messages
        ],
        "store": False,
    }
    eff_temp = temperature if temperature is not None else resolved.model.temperature
    if eff_temp is not None:
        base_kwargs["temperature"] = float(eff_temp)

    reasoning_kwargs = build_reasoning_kwargs(resolved)
    json_kwargs: dict[str, Any] = {"text": {"format": {"type": "json_object"}}} if json_mode else {}
    candidate_variants = _build_compat_variants(base_kwargs, reasoning_kwargs, json_kwargs)

    with _open_openai_client(resolved, timeout_seconds, allow_private=allow_private) as client:
        return _call_with_compat_fallback(
            candidate_variants,
            lambda kwargs: _extract_responses_output_text(client.responses.create(**kwargs)),
        )


def _default_openai_chat_caller(
    resolved: ResolvedModel,
    messages: Sequence[Mapping[str, str]],
    *,
    json_mode: bool,
    temperature: float | None,
    timeout_seconds: float,
    allow_private: bool | None = None,
) -> str:
    """Invoke an OpenAI-compatible chat or responses endpoint using the official `openai` Python SDK."""
    if resolved.protocol == PROTOCOL_OPENAI_RESPONSES:
        return _default_openai_responses_caller(
            resolved,
            messages,
            json_mode=json_mode,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
            allow_private=allow_private,
        )

    base_kwargs: dict[str, Any] = {
        "model": resolved.model.model_name,
        "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
    }
    eff_temp = temperature if temperature is not None else resolved.model.temperature
    if eff_temp is not None:
        base_kwargs["temperature"] = float(eff_temp)

    reasoning_kwargs = build_reasoning_kwargs(resolved)
    json_kwargs: dict[str, Any] = {"response_format": {"type": "json_object"}} if json_mode else {}
    candidate_variants = _build_compat_variants(base_kwargs, reasoning_kwargs, json_kwargs)

    def _invoke(client: Any, kwargs: dict[str, Any]) -> str:
        resp = client.chat.completions.create(**kwargs)
        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise RuntimeError("empty_choices")
        if getattr(choices[0], "finish_reason", None) in ("length", "content_filter"):
            raise RuntimeError("chat_incomplete")
        msg = getattr(choices[0], "message", None)
        content = getattr(msg, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("empty_content")
        return content

    with _open_openai_client(resolved, timeout_seconds, allow_private=allow_private) as client:
        return _call_with_compat_fallback(
            candidate_variants,
            lambda kwargs: _invoke(client, kwargs),
        )


def _validate_embedding_vectors(vectors: Any, expected_count: int) -> list[list[float]]:
    """Validate embedding batch shape and coerce elements into finite floats."""
    if not isinstance(vectors, Sequence) or isinstance(vectors, (str, bytes)):
        raise RuntimeError("invalid_embedding_response")
    if len(vectors) != expected_count:
        raise RuntimeError("embedding_count_mismatch")
    out: list[list[float]] = []
    expected_dim: int | None = None
    for vec in vectors:
        if not isinstance(vec, Sequence) or isinstance(vec, (str, bytes)) or len(vec) == 0:
            raise RuntimeError("empty_embedding")
        if expected_dim is None:
            expected_dim = len(vec)
        elif len(vec) != expected_dim:
            raise RuntimeError("embedding_dim_mismatch")
        floats: list[float] = []
        for raw_val in vec:
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                raise RuntimeError("invalid_embedding_value")
            fval = float(raw_val)
            if not math.isfinite(fval):
                raise RuntimeError("invalid_embedding_value")
            floats.append(fval)
        out.append(floats)
    return out


def _default_openai_embedding_caller(
    resolved: ResolvedModel,
    texts: Sequence[str],
    *,
    timeout_seconds: float,
    allow_private: bool | None = None,
) -> list[list[float]]:
    """Invoke an OpenAI-compatible embeddings endpoint using the non-redirecting SDK client."""
    text_list = [str(t) for t in texts]
    with _open_openai_client(resolved, timeout_seconds, allow_private=allow_private) as client:
        resp = client.embeddings.create(
            model=resolved.model.model_name,
            input=text_list,
        )
    data = getattr(resp, "data", None) or []
    if len(data) != len(text_list):
        raise RuntimeError("embedding_count_mismatch")
    indexed = [
        (getattr(item, "index", None), getattr(item, "embedding", None))
        for item in data
    ]
    if all(isinstance(i, int) and not isinstance(i, bool) for i, _ in indexed):
        if sorted(i for i, _ in indexed) == list(range(len(text_list))):
            indexed.sort(key=lambda pair: pair[0])
    return _validate_embedding_vectors([vec for _, vec in indexed], len(text_list))


def _default_systemone_caller(
    resolved: ResolvedModel,
    *,
    state: Any,
    questions: dict[str, dict[str, Any]],
    allow_private: bool | None = None,
) -> tuple[dict[str, DecisionAnswer], int]:
    client = SystemOneClient(
        base_url=resolved.provider.base_url,
        api_key=resolved.provider.api_key,
        model=resolved.model.model_name,
        timeout_seconds=resolved.effective_timeout_seconds,
        allow_private=allow_private,
    )
    return client.evaluate(state=state, questions=questions)


def _build_chat_decision_prompts(
    *,
    state: Any,
    questions: dict[str, dict[str, Any]],
    chat_wrapper_template: str | None = None,
) -> tuple[str, str]:
    """Convert a `/v1/systemone` multi-question choice spec into strict JSON Chat prompts."""
    schema_lines: list[str] = []
    for qid, qspec in questions.items():
        criteria = qspec.get("criteria") if isinstance(qspec, Mapping) else {}
        allowed = list(criteria.keys()) if isinstance(criteria, Mapping) else []
        schema_lines.append(
            f'  "{qid}": {{"choice": one of {json.dumps(allowed, ensure_ascii=False)}, "confidence": float 0.0..1.0}}'
        )
    joined_schema = ",\n".join(schema_lines)
    if isinstance(chat_wrapper_template, str) and chat_wrapper_template.strip():
        system_prompt = render_prompt_placeholders(
            chat_wrapper_template,
            {"schema_lines": joined_schema},
        )
    else:
        system_prompt = (
            "You are a precise routing classifier for the Shantou University Library WeChat assistant. "
            "Read the JSON state and answer EVERY question in `questions` by picking strictly one valid key "
            "from that question's `criteria` object. Return ONLY one valid JSON object matching:\n{\n"
            + joined_schema
            + "\n}\nDo not include markdown fences or extra prose."
        )
    user_payload = {
        "state": state,
        "questions": questions,
    }
    return system_prompt, json.dumps(user_payload, ensure_ascii=False)


def _parse_chat_decision_json(
    parsed: Mapping[str, Any],
    questions: dict[str, dict[str, Any]],
    *,
    protocol: str = PROTOCOL_OPENAI_CHAT,
) -> dict[str, DecisionAnswer]:
    """Validate and coerce an OpenAI Chat JSON response into DecisionAnswer map."""
    answers: dict[str, DecisionAnswer] = {}
    root = parsed.get("answers") if isinstance(parsed.get("answers"), Mapping) else parsed
    for qid, qspec in questions.items():
        criteria = qspec.get("criteria") if isinstance(qspec, Mapping) else {}
        allowed = set(criteria.keys()) if isinstance(criteria, Mapping) else set()
        optional = isinstance(qspec, Mapping) and qspec.get("optional") is True
        if optional and qid not in root:
            continue
        entry = root.get(qid)
        choice_val: str | None = None
        conf_val: float | None = None
        try:
            if isinstance(entry, str):
                choice_val = entry.strip()
            elif isinstance(entry, Mapping):
                raw_c = entry.get("choice") or entry.get("answer") or entry.get("label")
                if isinstance(raw_c, str):
                    choice_val = raw_c.strip()
                if "confidence" in entry:
                    raw_conf = entry["confidence"]
                    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float, str)):
                        raise ValueError(f"invalid confidence for {qid}")
                    conf_val = float(raw_conf)
                    if not 0.0 <= conf_val <= 1.0:
                        raise ValueError(f"invalid confidence for {qid}")
            if allowed and choice_val not in allowed:
                raise ValueError(f"invalid choice for {qid}: {choice_val!r}")
        except (ValueError, OverflowError):
            if optional:
                continue
            raise
        answers[qid] = DecisionAnswer(choice=choice_val, confidence=conf_val, protocol=protocol)
    return answers


ChatCallerFn = Callable[..., str]
EmbeddingCallerFn = Callable[..., list[list[float]]]
SystemOneCallerFn = Callable[..., tuple[dict[str, DecisionAnswer], int]]


class UnifiedModelRouter:
    """Slot-based model router with ordered fallback chains, OpenAI SDK chat/embedding, and SystemOne->Chat failover."""

    def __init__(
        self,
        registry: ModelRegistry,
        *,
        chat_caller: ChatCallerFn | None = None,
        embedding_caller: EmbeddingCallerFn | None = None,
        systemone_caller: SystemOneCallerFn | None = None,
        transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.registry = registry
        self._transient_retries = max(0, int(transient_retries))
        self._backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self._backoff_max_seconds = max(0.0, float(backoff_max_seconds))
        self._sleep_fn = sleep_fn
        self._concurrency_gate = _DynamicConcurrencyGate()

        if chat_caller is not None:
            self._chat_caller = chat_caller
        else:
            def _bound_chat_caller(
                resolved: ResolvedModel,
                messages: Sequence[Mapping[str, str]],
                *,
                json_mode: bool,
                temperature: float | None,
                timeout_seconds: float,
            ) -> str:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_openai_chat_caller(
                    resolved,
                    messages,
                    json_mode=json_mode,
                    temperature=temperature,
                    timeout_seconds=timeout_seconds,
                    allow_private=allow_priv,
                )

            self._chat_caller = _bound_chat_caller

        if embedding_caller is not None:
            self._embedding_caller = embedding_caller
        else:
            def _bound_embedding_caller(
                resolved: ResolvedModel,
                texts: Sequence[str],
                *,
                timeout_seconds: float,
            ) -> list[list[float]]:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_openai_embedding_caller(
                    resolved,
                    texts,
                    timeout_seconds=timeout_seconds,
                    allow_private=allow_priv,
                )

            self._embedding_caller = _bound_embedding_caller

        if systemone_caller is not None:
            self._systemone_caller = systemone_caller
        else:
            def _bound_systemone_caller(
                resolved: ResolvedModel,
                *,
                state: Any,
                questions: dict[str, dict[str, Any]],
            ) -> tuple[dict[str, DecisionAnswer], int]:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_systemone_caller(
                    resolved,
                    state=state,
                    questions=questions,
                    allow_private=allow_priv,
                )

            self._systemone_caller = _bound_systemone_caller

    def _effective_concurrency_limit(self, resolved: ResolvedModel) -> tuple[str, int]:
        """Return (endpoint_key, min_cap) across enabled providers sharing the same (origin, api_key)."""
        key = _endpoint_concurrency_key(resolved)
        fallback_cap = max(1, int(resolved.provider.max_concurrency or DEFAULT_PROVIDER_MAX_CONCURRENCY))
        sibling_caps: list[int] = []
        get_cfg = getattr(self.registry, "get_config", None)
        if callable(get_cfg):
            try:
                cfg = get_cfg()
                providers = getattr(cfg, "providers", ()) or ()
                for prov in providers:
                    if not getattr(prov, "enabled", True):
                        continue
                    if _provider_concurrency_key(prov) == key:
                        raw_cap = getattr(prov, "max_concurrency", None)
                        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
                            sibling_caps.append(raw_cap)
            except Exception:
                pass
        if not sibling_caps:
            return key, fallback_cap
        return key, min(sibling_caps)

    def _provider_slot(self, resolved: ResolvedModel) -> AbstractContextManager[None]:
        return self._concurrency_gate.slot(
            *self._effective_concurrency_limit(resolved),
            wait_seconds=min(_PROVIDER_QUEUE_TIMEOUT_SECONDS, resolved.effective_timeout_seconds),
        )

    def _sleep_backoff(
        self,
        *,
        slot_name: str,
        retry_round: int,
        delay: float,
        last_code: str,
        candidate_count: int,
    ) -> None:
        if delay <= 0:
            return
        log_warning(
            "llm",
            "llm.backoff_wait",
            f"槽位 {slot_name} 遇到瞬态错误（{last_code}），退避等待 {delay:.2f}s 后重试（第 {retry_round + 1}/{self._transient_retries} 轮）",
            flow_stage="模型路由 → 限流退避等待",
            detail={
                "slot": slot_name,
                "code": last_code,
                "delay_seconds": round(delay, 3),
                "retry_round": retry_round + 1,
                "max_retries": self._transient_retries,
                "retry_candidates": candidate_count,
            },
            also_stdlib=False,
        )
        _LOGGER.warning(
            "Model router backoff wait: slot=%s code=%s delay_s=%.2f retry_round=%d/%d",
            slot_name,
            last_code,
            delay,
            retry_round + 1,
            self._transient_retries,
            extra={"_runtime_log_recorded": True},
        )
        self._sleep_fn(delay)

    def is_slot_ready(self, slot_name: str) -> bool:
        resolved = self.registry.resolve_slot(slot_name)
        if slot_name == SLOT_TIER1_DECISION:
            return any(rm.protocol in VALID_PROTOCOLS for rm in resolved)
        if slot_name == SLOT_RAG_EMBEDDING:
            return any(
                rm.protocol in CHAT_COMPATIBLE_PROTOCOLS and "embedding" in rm.model.capabilities
                for rm in resolved
            )
        return any(rm.protocol in CHAT_COMPATIBLE_PROTOCOLS for rm in resolved)

    def chat_text(
        self,
        slot_name: str,
        messages: Sequence[Mapping[str, str]],
        *,
        json_mode: bool = False,
        temperature: float | None = None,
    ) -> ChatCallResult:
        """Execute chat completion across a slot's ordered primary -> fallbacks chain."""
        candidates = [
            rm
            for rm in self.registry.resolve_slot(slot_name)
            if rm.protocol in CHAT_COMPATIBLE_PROTOCOLS
        ]
        if not candidates:
            raise ModelRouterError("slot_unconfigured", f"槽位 {slot_name} 未配置可用对话模型")

        attempts: list[dict[str, Any]] = []
        last_code = "all_failed"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    with self._provider_slot(resolved):
                        content = self._chat_caller(
                            resolved,
                            messages,
                            json_mode=json_mode,
                            temperature=temperature,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    if not isinstance(content, str) or not content.strip():
                        raise RuntimeError("empty_content")
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    if json_mode:
                        # Validate JSON immediately so malformed output triggers failover to fallback model!
                        extract_json_object(content)
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": True,
                            "error": "",
                            "duration_ms": dur_ms,
                        }
                    )
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"模型对话调用成功：{resolved.id}（slot={slot_name}）",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "json_mode": json_mode,
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"模型路由备选接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=dur_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                            also_stdlib=False,
                        )
                        _LOGGER.info(
                            "Model failover succeeded: slot=%s used_model=%s attempt=%d/%d duration_ms=%d",
                            slot_name,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            dur_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return ChatCallResult(
                        content=content,
                        model_id=resolved.id,
                        provider_id=resolved.provider.id,
                        model_name=resolved.model.model_name,
                        duration_ms=dur_ms,
                        attempts=tuple(attempts),
                        fallback_used=idx > 0,
                    )
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    code = "llm_invalid_json" if isinstance(exc, ValueError) and json_mode else _safe_exc_code(exc)
                    last_code = code
                    if code in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = code
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(code):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = code
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": False,
                            "error": code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"模型候选调用失败：{resolved.id}（slot={slot_name}，code={code}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Model call failed: slot=%s model=%s attempt=%d/%d code=%s duration_ms=%d",
                        slot_name,
                        resolved.id,
                        idx + 1,
                        len(candidates),
                        code,
                        dur_ms,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = self._backoff_base_seconds
            next_code = last_retryable_code or last_code
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(self._backoff_base_seconds, 1.0)
                next_code = last_network_code or last_code
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=self._backoff_max_seconds,
                retry_after=max_retry_after,
            )
            self._sleep_backoff(
                slot_name=slot_name,
                retry_round=retry_round,
                delay=delay,
                last_code=next_code,
                candidate_count=len(next_pending),
            )
            pending = next_pending

        log_error(
            "llm",
            "llm.all_failed",
            f"槽位 {slot_name} 全部 {len(candidates)} 个对话候选模型失败（last={last_code}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_code,
                "attempts": attempts,
            },
        )
        raise ModelRouterError(
            last_code,
            f"槽位 {slot_name} 全部 {len(candidates)} 个候选模型调用失败（last={last_code}）",
            attempts=attempts,
        )

    def chat_json(
        self,
        slot_name: str,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float | None = 0.1,
    ) -> tuple[dict[str, Any], ChatCallResult]:
        """Execute JSON-mode chat completion with failover and return (parsed_dict, result)."""
        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        res = self.chat_text(
            slot_name,
            messages,
            json_mode=True,
            temperature=temperature,
        )
        return extract_json_object(res.content), res

    def embed_texts(
        self,
        slot_name: str,
        texts: Sequence[str],
    ) -> list[list[float]]:
        """Execute embeddings across a slot's ordered same-model mirror failover chain."""
        candidates = [
            rm
            for rm in self.registry.resolve_slot(slot_name)
            if rm.protocol in CHAT_COMPATIBLE_PROTOCOLS and "embedding" in rm.model.capabilities
        ]
        if not candidates:
            raise ModelRouterError("slot_unconfigured", f"槽位 {slot_name} 未配置可用 Embedding 模型")

        text_list = [str(t) for t in texts]
        if not text_list:
            return []

        attempts: list[dict[str, Any]] = []
        last_code = "all_failed"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    with self._provider_slot(resolved):
                        raw_vectors = self._embedding_caller(
                            resolved,
                            text_list,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    vectors = _validate_embedding_vectors(raw_vectors, len(text_list))
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": True,
                            "error": "",
                            "duration_ms": dur_ms,
                        }
                    )
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"模型向量调用成功：{resolved.id}（slot={slot_name}，batch={len(text_list)}）",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "batch_size": len(text_list),
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"向量模型备选接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=dur_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                            also_stdlib=False,
                        )
                        _LOGGER.info(
                            "Model failover succeeded: slot=%s used_model=%s attempt=%d/%d duration_ms=%d",
                            slot_name,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            dur_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return vectors
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    code = _safe_exc_code(exc)
                    last_code = code
                    if code in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = code
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(code):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = code
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": False,
                            "error": code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"向量候选模型失败：{resolved.id}（slot={slot_name}，code={code}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Model call failed: slot=%s model=%s attempt=%d/%d code=%s duration_ms=%d",
                        slot_name,
                        resolved.id,
                        idx + 1,
                        len(candidates),
                        code,
                        dur_ms,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = self._backoff_base_seconds
            next_code = last_retryable_code or last_code
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(self._backoff_base_seconds, 1.0)
                next_code = last_network_code or last_code
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=self._backoff_max_seconds,
                retry_after=max_retry_after,
            )
            self._sleep_backoff(
                slot_name=slot_name,
                retry_round=retry_round,
                delay=delay,
                last_code=next_code,
                candidate_count=len(next_pending),
            )
            pending = next_pending

        log_error(
            "llm",
            "llm.all_failed",
            f"槽位 {slot_name} 全部 {len(candidates)} 个向量候选模型失败（last={last_code}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_code,
                "attempts": attempts,
            },
        )
        raise ModelRouterError(
            last_code,
            f"槽位 {slot_name} 全部 {len(candidates)} 个候选模型调用失败（last={last_code}）",
            attempts=attempts,
        )

    def evaluate_decision(
        self,
        *,
        state: Any,
        questions: dict[str, dict[str, Any]],
        slot_name: str = SLOT_TIER1_DECISION,
        chat_wrapper_template: str | None = None,
        prompt_catalog: Any = None,
    ) -> tuple[dict[str, DecisionAnswer], int]:
        """Evaluate Tier 1b decision across ordered chain, seamlessly failing over SystemOne -> OpenAI Chat JSON."""
        candidates = self.registry.resolve_slot(slot_name)
        if not candidates:
            raise DecisionClientError("unconfigured")

        attempts: list[dict[str, Any]] = []
        last_reason = "error"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        decision_base = min(self._backoff_base_seconds, 1.0)
        decision_cap = min(self._backoff_max_seconds, 4.0)
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    if resolved.protocol == "systemone":
                        with self._provider_slot(resolved):
                            answers, duration_ms = self._systemone_caller(
                                resolved,
                                state=state,
                                questions=questions,
                            )
                        dur_ms = int(duration_ms)
                        log_debug(
                            "llm",
                            "llm.call_ok",
                            f"决策模型调用成功：{resolved.id}（protocol=systemone）",
                            duration_ms=dur_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                        )
                        if idx > 0:
                            log_info(
                                "llm",
                                "llm.failover_ok",
                                f"决策备选模型接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                                flow_stage="模型路由 → 备选模型接管",
                                duration_ms=dur_ms,
                                detail={
                                    "slot": slot_name,
                                    "model_id": resolved.id,
                                    "provider_id": resolved.provider.id,
                                    "protocol": resolved.protocol,
                                    "attempt": idx + 1,
                                    "total_candidates": len(candidates),
                                    "retry_round": retry_round,
                                },
                            )
                        return answers, dur_ms

                    # Fallback or primary ordinary OpenAI Chat model doing strict JSON routing!
                    effective_wrapper = chat_wrapper_template
                    if (
                        not (isinstance(effective_wrapper, str) and effective_wrapper.strip())
                        and prompt_catalog is not None
                    ):
                        getter = getattr(prompt_catalog, "get_prompt_text", None)
                        if callable(getter):
                            effective_wrapper = getter("tier1_decision_chat_wrapper")
                    sys_prompt, usr_prompt = _build_chat_decision_prompts(
                        state=state,
                        questions=questions,
                        chat_wrapper_template=effective_wrapper,
                    )
                    with self._provider_slot(resolved):
                        raw = self._chat_caller(
                            resolved,
                            [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": usr_prompt},
                            ],
                            json_mode=True,
                            temperature=0.0,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    try:
                        parsed = extract_json_object(raw)
                    except (ValueError, OverflowError):
                        raise DecisionClientError("llm_invalid_json") from None
                    try:
                        answers = _parse_chat_decision_json(parsed, questions, protocol=resolved.protocol)
                    except (ValueError, OverflowError):
                        raise DecisionClientError("llm_invalid_decision") from None
                    duration_ms = int(round((time.monotonic() - t0) * 1000))
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"决策模型调用成功：{resolved.id}（protocol={resolved.protocol}）",
                        duration_ms=duration_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"决策备选模型接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=duration_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                            also_stdlib=False,
                        )
                        _LOGGER.info(
                            "Tier 1b decision failover succeeded via %s: model=%s attempt=%d/%d duration_ms=%d",
                            resolved.protocol,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            duration_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return answers, duration_ms
                except DecisionClientError as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    last_reason = exc.reason_code
                    if last_reason in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = last_reason
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(last_reason):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = last_reason
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "ok": False,
                            "error": exc.reason_code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"决策候选模型失败：{resolved.id}（protocol={resolved.protocol}，code={exc.reason_code}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": exc.reason_code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Decision candidate failed: model=%s protocol=%s attempt=%d/%d reason=%s",
                        resolved.id,
                        resolved.protocol,
                        idx + 1,
                        len(candidates),
                        exc.reason_code,
                        extra={"_runtime_log_recorded": True},
                    )
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    last_reason = _safe_exc_code(exc)
                    if last_reason in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = last_reason
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(last_reason):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = last_reason
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "ok": False,
                            "error": last_reason,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"决策候选模型失败：{resolved.id}（protocol={resolved.protocol}，code={last_reason}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": last_reason,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Decision candidate failed: model=%s protocol=%s attempt=%d/%d reason=%s",
                        resolved.id,
                        resolved.protocol,
                        idx + 1,
                        len(candidates),
                        last_reason,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = decision_base
            next_code = last_retryable_code or last_reason
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(decision_base, 0.5)
                next_code = last_network_code or last_reason
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=decision_cap,
                retry_after=max_retry_after,
            )
            self._sleep_backoff(
                slot_name=slot_name,
                retry_round=retry_round,
                delay=delay,
                last_code=next_code,
                candidate_count=len(next_pending),
            )
            pending = next_pending

        log_error(
            "llm",
            "llm.all_failed",
            f"槽位 {slot_name} 全部 {len(candidates)} 个决策候选模型失败（last={last_reason}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_reason,
                "attempts": attempts,
            },
        )
        raise DecisionClientError(last_reason)

    def probe_model(self, model_id: str) -> dict[str, Any]:
        """Run a fast, safe single-model connectivity probe for `/dashboard/admin/models`."""
        resolved = self.registry.resolve_model(model_id)
        if resolved is None:
            return {
                "ok": False,
                "model_id": model_id,
                "duration_ms": 0,
                "code": "not_found",
                "message": f"未找到模型：{model_id}",
                "preview": "",
            }
        t0 = time.monotonic()
        try:
            if resolved.protocol == "systemone":
                with self._provider_slot(resolved):
                    answers, dur = self._systemone_caller(
                        resolved,
                        state={"question": "图书馆几点开门？"},
                        questions={
                            "route": {
                                "type": "choice",
                                "instructions": "选择路由",
                                "criteria": {"public_qa": "公开咨询", "unknown": "其他"},
                            }
                        },
                    )
                route_ans = answers.get("route")
                choice = route_ans.choice if route_ans else ""
                return {
                    "ok": True,
                    "model_id": resolved.id,
                    "provider_id": resolved.provider.id,
                    "model_name": resolved.model.model_name,
                    "protocol": resolved.protocol,
                    "duration_ms": int(dur),
                    "code": "ok",
                    "message": "SystemOne 连通正常",
                    "preview": f"route={choice}",
                }

            if "embedding" in resolved.model.capabilities and "chat" not in resolved.model.capabilities:
                with self._provider_slot(resolved):
                    raw_vectors = self._embedding_caller(
                        resolved,
                        ["图书馆开馆时间测试"],
                        timeout_seconds=min(15.0, resolved.effective_timeout_seconds),
                    )
                vectors = _validate_embedding_vectors(raw_vectors, 1)
                dim = len(vectors[0])
                dur = int(round((time.monotonic() - t0) * 1000))
                return {
                    "ok": True,
                    "model_id": resolved.id,
                    "provider_id": resolved.provider.id,
                    "model_name": resolved.model.model_name,
                    "protocol": resolved.protocol,
                    "duration_ms": dur,
                    "code": "ok",
                    "message": f"Embedding 连通正常（向量维度 {dim}）",
                    "preview": f"dim={dim}",
                }

            with self._provider_slot(resolved):
                reply = self._chat_caller(
                    resolved,
                    [{"role": "user", "content": "Reply with one word: ok"}],
                    json_mode=False,
                    temperature=0.0,
                    timeout_seconds=min(15.0, resolved.effective_timeout_seconds),
                )
            dur = int(round((time.monotonic() - t0) * 1000))
            proto_label = (
                "OpenAI Responses"
                if resolved.protocol == PROTOCOL_OPENAI_RESPONSES
                else "OpenAI Chat"
            )
            return {
                "ok": True,
                "model_id": resolved.id,
                "provider_id": resolved.provider.id,
                "model_name": resolved.model.model_name,
                "protocol": resolved.protocol,
                "duration_ms": dur,
                "code": "ok",
                "message": f"{proto_label} 连通正常",
                "preview": reply.strip()[:80],
            }
        except Exception as exc:
            dur = int(round((time.monotonic() - t0) * 1000))
            code = exc.reason_code if isinstance(exc, DecisionClientError) else _safe_exc_code(exc)
            return {
                "ok": False,
                "model_id": resolved.id,
                "provider_id": resolved.provider.id,
                "model_name": resolved.model.model_name,
                "protocol": resolved.protocol,
                "duration_ms": dur,
                "code": code,
                "message": f"连通测试失败（{code}）",
                "preview": "",
            }
