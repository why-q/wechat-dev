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
