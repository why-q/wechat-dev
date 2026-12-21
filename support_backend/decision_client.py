"""HTTP JSON client for `/v1/systemone` decision models (`decision-model-preview`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import math
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request as URLRequest

from .shared import build_ssrf_safe_opener, validate_http_base_url


DEFAULT_DECISION_MODEL = "decision-model-preview"
DEFAULT_DECISION_TIMEOUT_SECONDS = 3.0
_MAX_RESPONSE_BYTES = 1 * 1024 * 1024


def _validate_timeout_seconds(timeout_seconds: object) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("Decision timeout must be positive and finite")
    return float(timeout_seconds)


_NO_REDIRECT_OPENER = build_ssrf_safe_opener(no_redirect=True, http_loopback_only=True)


def _parse_retry_after_header(headers: Any) -> float | None:
    """Get the positive delay from a Retry-After delta or HTTP date."""
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    value = str(raw).strip()
    try:
        delay = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = retry_at.timestamp() - time.time()
        except (ValueError, OverflowError):
            return None
    return delay if math.isfinite(delay) and delay > 0 else None


class DecisionClientError(RuntimeError):
    """Safe error raised when a `/v1/systemone` decision request fails or times out."""

    def __init__(
        self,
        reason_code: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.reason_code = reason_code
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(reason_code)


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    """Normalized per-question answer with protocol set by the adapter, not the model."""

    choice: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] | None = None
    probability: float | None = None
    score: float | None = None
    protocol: str = "systemone"


def build_systemone_url(base_url: str, *, allow_private: bool | None = None) -> str:
    """Normalize a site root (or /v1 URL) into a validated `.../v1/systemone` URL."""
    cleaned = validate_http_base_url(
        base_url,
        field_name="SUPPORT_DECISION_BASE_URL",
        allow_private=allow_private,
    )
    parsed = urlsplit(cleaned)

    path = parsed.path.rstrip("/")
    if path.endswith("/v1/systemone"):
        target_path = path
    elif path.endswith("/v1"):
        target_path = f"{path}/systemone"
    elif path:
        target_path = f"{path}/v1/systemone"
    else:
        target_path = "/v1/systemone"
    return urlunsplit((parsed.scheme, parsed.netloc, target_path, "", ""))


def _coerce_float(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) else None
    return None


def _parse_prob_map(raw: object) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    parsed: dict[str, float] = {}
    for k, v in raw.items():
        val = _coerce_float(v)
        if isinstance(k, str) and val is not None:
            parsed[k] = val
    return parsed


def _parse_answer(raw: object) -> DecisionAnswer:
    if not isinstance(raw, dict):
        if isinstance(raw, str):
            return DecisionAnswer(choice=raw)
        return DecisionAnswer()
    choice_val = raw.get("choice")
    if choice_val is None and isinstance(raw.get("answer"), str):
        choice_val = raw.get("answer")
    if choice_val is None and isinstance(raw.get("label"), str):
        choice_val = raw.get("label")
    confidence = raw.get("confidence")
    if confidence is not None and (
        not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not 0.0 <= confidence <= 1.0
    ):
        raise DecisionClientError("invalid_confidence")
    return DecisionAnswer(
        choice=str(choice_val) if isinstance(choice_val, str) else None,
        confidence=float(confidence) if confidence is not None else None,
        probabilities=_parse_prob_map(raw.get("probabilities")),
        probability=_coerce_float(raw.get("probability")),
        score=_coerce_float(raw.get("score")),
    )


class SystemOneClient:
    """Thin `/v1/systemone` HTTP client supporting multi-question `choice`, `noul`, and `score`."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_DECISION_MODEL,
        timeout_seconds: float = DEFAULT_DECISION_TIMEOUT_SECONDS,
        allow_private: bool | None = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("Decision API key must not be empty")
        if "\r" in api_key or "\n" in api_key:
            raise ValueError("Decision API key must not contain CR or LF characters")
        validated_timeout = _validate_timeout_seconds(timeout_seconds)
        self.endpoint_url = build_systemone_url(base_url, allow_private=allow_private)
        self.api_key = api_key.strip()
        self.model = model.strip() or DEFAULT_DECISION_MODEL
        self.timeout_seconds = validated_timeout
        self._allow_private = allow_private

    def evaluate(
        self,
        *,
        state: Any,
        questions: dict[str, dict[str, Any]],
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, DecisionAnswer], int]:
        """Call `/v1/systemone` synchronously and return parsed per-question answers and duration_ms."""
        effective_timeout = (
            self.timeout_seconds
            if timeout_seconds is None
            else _validate_timeout_seconds(timeout_seconds)
        )
        provider_questions = questions
        if any(question.get("optional") is True for question in questions.values()):
            provider_questions = {
                qid: {key: value for key, value in question.items() if key != "optional"}
                if question.get("optional") is True else question
                for qid, question in questions.items()
            }
        payload = {
            "model": self.model,
            "state": state,
            "questions": provider_questions,
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = URLRequest(
            self.endpoint_url,
            data=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "WeChatSupportRouter/1.0",
            },
            method="POST",
        )
        req._ssrf_allow_private = self._allow_private
        started_at = time.monotonic()
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=effective_timeout) as resp:
                try:
                    raw_bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
                except TypeError:
                    raw_bytes = resp.read()
        except HTTPError as exc:
            retry_after = _parse_retry_after_header(exc.headers)
            try:
                exc.close()
            except Exception:
                pass
            raise DecisionClientError(
                f"http_{exc.code}",
                status_code=exc.code,
                retry_after=retry_after,
            ) from None
        except (TimeoutError, OSError, URLError, HTTPException) as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(exc).lower():
                raise DecisionClientError("timeout") from None
            raise DecisionClientError(f"transport_{type(exc).__name__}") from None

        duration_ms = round((time.monotonic() - started_at) * 1000)
        if len(raw_bytes) > _MAX_RESPONSE_BYTES:
            raise DecisionClientError("response_too_large")
        try:
            raw_text = raw_bytes.decode("utf-8")
            data = json.loads(raw_text)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise DecisionClientError("invalid_json") from None
        if not isinstance(data, dict):
            raise DecisionClientError("non_object_response")

        raw_answers = data.get("answers")
        if not isinstance(raw_answers, dict):
            # Support gateways wrapping response inside `data` or `results`.
            raw_answers = data.get("data") if isinstance(data.get("data"), dict) else data.get("results")
        if not isinstance(raw_answers, dict):
            raise DecisionClientError("missing_answers")

        answers = {}
        for qid, question in questions.items():
            try:
                if qid not in raw_answers:
                    raise DecisionClientError("missing_answers")
                answer = _parse_answer(raw_answers[qid])
                if question.get("type", "choice") == "choice" and answer.choice not in question["criteria"]:
                    raise DecisionClientError("invalid_choice")
            except (DecisionClientError, OverflowError):
                if question.get("optional") is True:
                    continue
                raise
            answers[qid] = answer
        return answers, duration_ms
