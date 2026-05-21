# Adapted from:
#   /Users/suedagul/hermes investigation/hermes-agent/agent/process_bootstrap.py
#     — lazy-load proxy pattern for ``openai.OpenAI`` (file:39-60).
#   /Users/suedagul/hermes investigation/hermes-agent/agent/retry_utils.py
#     — jittered_backoff (full file).
#   /Users/suedagul/hermes investigation/hermes-agent/agent/error_classifier.py
#     — classification taxonomy (file:24-62) and status-code branches
#       (file:618-738) — collapsed to a 5-bucket helper since we don't need
#       Hermes' provider-fallback / credential-rotation machinery.
#   /Users/suedagul/hermes investigation/hermes-agent/agent/chat_completion_helpers.py
#     — chat.completions.create call shape (file:138, 1063, 1106).
# Modifications:
#   - One env-driven config (ADR-006) — no PROVIDER_REGISTRY, no fallback chain.
#   - Phase 1: ``complete_streaming`` was a NotImplementedError stub.
#   - Phase 2: ``complete_streaming`` yields raw SDK chunks; before-first-delta
#     retries with jittered backoff (mirrors Hermes' chat_completion_helpers.py
#     :1648 ``_max_stream_retries`` gated on the deltas_were_sent flag at
#     :1685). Mid-stream retries deferred — they need a tool-call accumulator
#     that the harness doesn't own until Phase 3.
#   - No usage tracking / cost estimation.
#   - Retry only on rate_limit / server_error / network. Auth errors never retry.
"""OpenAI-compatible LLM client for the tilegame-harness.

One :class:`LLMClient` per agent process. The OpenAI SDK is imported lazily
on first :meth:`complete` call so cold-start CLI commands (``--help``,
config validation, dry-run prompt assembly) don't pay the ~240ms import
cost. Pattern from ``hermes-agent/agent/process_bootstrap.py:39-60``.

Retries use jittered exponential backoff (ported from
``hermes-agent/agent/retry_utils.py``). Errors are bucketed by
:func:`classify_error` into rate_limit / auth / network / server_error /
other; only the transient buckets (rate_limit, server_error, network) are
retried.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Any

from harness.config import Config

logger = logging.getLogger(__name__)

# Cache the SDK class at module level so we only pay the import cost once
# per process. Pattern from process_bootstrap.py:36-45.
_OPENAI_CLS_CACHE: type | None = None


def _load_openai_cls() -> type:
    """Import and cache ``openai.OpenAI`` on first call."""
    global _OPENAI_CLS_CACHE
    if _OPENAI_CLS_CACHE is None:
        from openai import OpenAI as _cls
        _OPENAI_CLS_CACHE = _cls
    return _OPENAI_CLS_CACHE


# Error buckets — see ``hermes/agent/error_classifier.py:24-62`` for the
# full Hermes taxonomy. We keep five buckets: the three transient ones
# (rate_limit, server_error, network) are retried; auth and other are not.
_ERROR_RATE_LIMIT = "rate_limit"
_ERROR_AUTH = "auth"
_ERROR_NETWORK = "network"
_ERROR_SERVER = "server_error"
_ERROR_OTHER = "other"

_RETRYABLE_BUCKETS = frozenset({_ERROR_RATE_LIMIT, _ERROR_SERVER, _ERROR_NETWORK})


def classify_error(error: Exception) -> str:
    """Bucket an exception for retry decision.

    Returns one of ``"rate_limit"``, ``"auth"``, ``"network"``,
    ``"server_error"``, ``"other"``.

    Mirrors the Hermes taxonomy in
    ``hermes-agent/agent/error_classifier.py:24-62`` but collapsed —
    we don't need credential rotation or provider fallback in v1.
    """
    status_code = _extract_status(error)
    name = type(error).__name__

    # Walk Hermes' status-code branches (error_classifier.py:633-737).
    if status_code is not None:
        if status_code in (401, 403):
            return _ERROR_AUTH
        if status_code == 429:
            return _ERROR_RATE_LIMIT
        if status_code in (500, 502, 503, 504, 529):
            return _ERROR_SERVER
        if 400 <= status_code < 500:
            return _ERROR_OTHER
        if 500 <= status_code < 600:
            return _ERROR_SERVER

    # OpenAI SDK exception class names (error_classifier.py:271-290).
    if name in ("APIConnectionError", "APITimeoutError"):
        return _ERROR_NETWORK
    if name == "RateLimitError":
        return _ERROR_RATE_LIMIT
    if name in ("AuthenticationError", "PermissionDeniedError"):
        return _ERROR_AUTH
    if name in ("InternalServerError",):
        return _ERROR_SERVER

    # Builtin transport / IO errors.
    if isinstance(error, (TimeoutError, ConnectionError)):
        return _ERROR_NETWORK

    return _ERROR_OTHER


def _extract_status(error: Exception) -> int | None:
    """Extract an HTTP status code from the exception or its cause chain.

    Mirrors error_classifier.py:1022-1038 but capped at one level — the
    OpenAI SDK exception always carries .status_code directly.
    """
    code = getattr(error, "status_code", None)
    if isinstance(code, int):
        return code
    code = getattr(error, "status", None)
    if isinstance(code, int) and 100 <= code < 600:
        return code
    return None


def jittered_backoff(
    attempt: int,
    *,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    jitter_ratio: float = 0.5,
) -> float:
    """Compute a jittered exponential backoff delay (seconds).

    Vendored in spirit from ``hermes-agent/agent/retry_utils.py:19-57``.
    Decorrelated jitter prevents thundering-herd retries when multiple
    agents in the same process hit the same rate-limited provider.

    Args:
        attempt: 1-based retry attempt number.
        base_delay: Base delay in seconds for attempt 1.
        max_delay: Maximum delay cap in seconds.
        jitter_ratio: Fraction of computed delay to use as random jitter
            range. ``0.5`` means jitter is uniform in [0, 0.5 * delay].

    Returns:
        Delay in seconds: ``min(base * 2^(attempt-1), max_delay) + jitter``.
    """
    import random

    exponent = max(0, attempt - 1)
    if exponent >= 63 or base_delay <= 0:
        delay = max_delay
    else:
        delay = min(base_delay * (2 ** exponent), max_delay)
    return delay + random.uniform(0, jitter_ratio * delay)


class LLMClient:
    """OpenAI-compatible LLM client with retry + lazy SDK import.

    One instance per agent process. The OpenAI client itself is created
    lazily on first :meth:`complete` call (saves ~240ms cold-start cost —
    see process_bootstrap.py:39-60).

    Per ADR-006: the underlying transport is always OpenAI-compatible.
    The provider name (``config.llm_provider``) is a label for logs only;
    swapping providers means editing ``.env``, not the code.
    """

    def __init__(
        self,
        config: Config,
        *,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 30.0,
    ):
        self.config = config
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self.retry_max_delay = retry_max_delay
        # Lazy: created on first complete() call.
        self._client: Any | None = None

    @property
    def client(self) -> Any:
        """The underlying ``openai.OpenAI`` instance. Built lazily."""
        if self._client is None:
            cls = _load_openai_cls()
            self._client = cls(
                api_key=self.config.llm_api_key,
                base_url=self.config.llm_base_url,
            )
        return self._client

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a synchronous chat completion with retry on transient errors.

        Mirrors the call shape in
        ``chat_completion_helpers.py:138`` (the single
        ``client.chat.completions.create(**api_kwargs)`` call site).

        Args:
            messages: OpenAI-style messages list. The first message is
                typically the assembled system prompt from
                :class:`harness.prompt.PromptBuilder`.
            tools: OpenAI tool-spec list (or None when no tools).
            model: Override the configured model for this call.
            **kwargs: Forwarded to the SDK (``temperature``, ``max_tokens``,
                ``tool_choice``, etc.).

        Returns:
            The full SDK response object — the caller pulls
            ``response.choices[0].message`` and ``.tool_calls`` from it.

        Raises:
            The last exception if all retries are exhausted, or the
            non-retryable error immediately (e.g. ``auth``).
        """
        # ``temperature`` falls through to the SDK unless caller overrides.
        kwargs.setdefault("temperature", self.config.temperature)

        api_kwargs: dict[str, Any] = {
            "model": model or self.config.llm_model,
            "messages": messages,
            **kwargs,
        }
        if tools:
            api_kwargs["tools"] = tools

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self.client.chat.completions.create(**api_kwargs)
            except Exception as exc:  # noqa: BLE001 — classify then decide
                bucket = classify_error(exc)
                last_error = exc
                if bucket not in _RETRYABLE_BUCKETS or attempt == self.max_retries:
                    logger.warning(
                        "LLM call failed (%s, attempt %d/%d): %s",
                        bucket, attempt, self.max_retries, exc,
                    )
                    raise
                delay = jittered_backoff(
                    attempt,
                    base_delay=self.retry_base_delay,
                    max_delay=self.retry_max_delay,
                )
                logger.info(
                    "LLM call retrying after %s (attempt %d/%d): sleeping %.2fs",
                    bucket, attempt, self.max_retries, delay,
                )
                time.sleep(delay)

        # Unreachable — the loop either returns or raises.
        assert last_error is not None
        raise last_error

    def complete_streaming(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """Stream chat completion deltas, yielding raw SDK chunks.

        Mirrors the Hermes call site at
        ``hermes-agent/agent/chat_completion_helpers.py:1329`` —
        ``stream = ...chat.completions.create(stream=True, ...)`` — and the
        retry pattern at ``:1648`` (``_max_stream_retries``).

        Phase 2 ships **before-first-delta retries only**. Mid-stream
        retries (Hermes' partial-state recovery when a tool call is
        in-flight, file:1685-1769) are deferred — they need an in-flight
        tool-call accumulator that the harness doesn't have yet (we don't
        own the tool-streaming protocol until Phase 3). When the first
        chunk has already been yielded, an exception propagates without
        retry. This matches Hermes' "deltas_were_sent" gate (file:1685);
        retrying after partial delivery would duplicate text to the
        caller.

        Chunk shape is left as-is — yields whatever the OpenAI SDK
        ``Stream`` iterator returns (``ChatCompletionChunk`` objects).
        Callers consume ``chunk.choices[0].delta`` themselves; we don't
        normalize into a harness-private delta type because the SDK's
        chunk shape is already provider-agnostic (every OpenAI-compatible
        provider returns the same shape per ADR-006).

        Args:
            messages: OpenAI-style messages list.
            tools: OpenAI tool-spec list. Tool-streaming aggregation is
                not implemented in Phase 2 — when tool deltas come back
                in the stream, the chunks are forwarded verbatim and the
                caller is responsible for accumulating them. Phase 3
                will revisit this when the loop driver lands.
            model: Override the configured model for this call.
            **kwargs: Forwarded to the SDK (``temperature``, ``max_tokens``,
                ``tool_choice``, etc.). ``stream`` is set unconditionally
                and any caller-supplied value is ignored.

        Yields:
            Raw chunks from the OpenAI SDK stream
            (``openai.types.chat.ChatCompletionChunk``).

        Raises:
            The last exception if all before-first-delta retries are
            exhausted, or the non-retryable error immediately (e.g.
            ``auth``). Mid-stream exceptions propagate without retry.
        """
        kwargs.setdefault("temperature", self.config.temperature)
        # ``stream`` is the whole point — strip any caller override to
        # avoid an accidental ``stream=False`` quietly degrading the call.
        kwargs.pop("stream", None)

        api_kwargs: dict[str, Any] = {
            "model": model or self.config.llm_model,
            "messages": messages,
            "stream": True,
            **kwargs,
        }
        if tools:
            api_kwargs["tools"] = tools

        # Before-first-delta retry loop. Once any chunk has been yielded
        # we hand off to the caller and stop retrying — mirrors Hermes'
        # deltas_were_sent gate at chat_completion_helpers.py:1685.
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                stream = self.client.chat.completions.create(**api_kwargs)
            except Exception as exc:  # noqa: BLE001 — classify then decide
                bucket = classify_error(exc)
                last_error = exc
                if bucket not in _RETRYABLE_BUCKETS or attempt == self.max_retries:
                    logger.warning(
                        "LLM stream open failed (%s, attempt %d/%d): %s",
                        bucket, attempt, self.max_retries, exc,
                    )
                    raise
                delay = jittered_backoff(
                    attempt,
                    base_delay=self.retry_base_delay,
                    max_delay=self.retry_max_delay,
                )
                logger.info(
                    "LLM stream retrying after %s (attempt %d/%d): sleeping %.2fs",
                    bucket, attempt, self.max_retries, delay,
                )
                time.sleep(delay)
                continue

            # Stream successfully opened. From here on, exceptions raised
            # by iteration propagate unretried (see docstring).
            yield from stream
            return

        # Unreachable — the loop either yields-and-returns or raises.
        assert last_error is not None
        raise last_error  # pragma: no cover
