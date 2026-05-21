# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/auxiliary_client.py
# Modifications:
#   - Hermes' ``auxiliary_client.py`` is ~5,500 lines covering Codex /
#     Anthropic / OpenAI / Nous / Gemini / Bedrock adapters, OAuth
#     token rotation via credential_pool, per-provider model defaults,
#     temperature pinning, special-case extra_body for Nous, etc.
#   - The harness already has an OpenAI-compatible :class:`LLMClient`
#     (per ADR-006). We don't need a parallel client; we need a thin
#     wrapper that calls the same SDK shape with optionally-overridden
#     model + base_url + api_key for the aux-summarization path.
#   - The wrapper falls back to the main config when aux env vars are
#     unset — same pattern as Hermes' ``_get_aux_model_for_provider``
#     (auxiliary_client.py:242), just simpler.
"""Auxiliary LLM client wrapper for context-compression summaries.

The compressor calls a cheap/fast model to summarize the middle turns.
Hermes ships a fully separate client (``auxiliary_client.py``); we only
need a thin shim that constructs an ``openai.OpenAI`` against the aux
endpoint when ``LLM_AUX_*`` env vars are set, and falls back to the main
:class:`harness.llm.client.LLMClient` otherwise.

The returned callable has Hermes' ``call_llm`` shape:
    callable(messages=..., max_tokens=..., **kwargs) -> response
where ``response`` is the OpenAI SDK's ``ChatCompletion`` object so the
compressor can read ``response.choices[0].message.content``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from harness.config import Config

logger = logging.getLogger(__name__)


def build_aux_call_llm(config: Config) -> Callable[..., Any]:
    """Return a ``call_llm(messages, max_tokens, **kw) -> response`` callable.

    The callable hits the OpenAI-compatible endpoint configured by the
    ``LLM_AUX_*`` env vars when present, falling back to the main
    config when any of them are unset. This mirrors Hermes'
    auxiliary-client fallback behavior at ``auxiliary_client.py:242``
    where an unset ``auxiliary.compression.model`` reuses the main
    model.

    The returned shape (``response.choices[0].message.content``) matches
    what :meth:`ContextCompressor._generate_summary` reads — see Hermes
    ``context_compressor.py:1072``.
    """
    aux_model = config.llm_aux_model or config.llm_model
    aux_base_url = config.llm_aux_base_url or config.llm_base_url
    aux_api_key = config.llm_aux_api_key or config.llm_api_key

    # Lazy import + lazy client construction — mirrors the lazy pattern
    # in :mod:`harness.llm.client` (process_bootstrap.py:39-60 in Hermes).
    # Build once, capture in the closure.
    client: Any = None

    def _ensure_client() -> Any:
        nonlocal client
        if client is None:
            from openai import OpenAI
            client = OpenAI(api_key=aux_api_key, base_url=aux_base_url)
            logger.debug(
                "aux LLM client initialized model=%s base_url=%s",
                aux_model, aux_base_url,
            )
        return client

    def call_llm(
        *,
        messages: list[dict[str, Any]],
        max_tokens: int | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Synchronous chat completion against the aux endpoint.

        Args:
            messages: OpenAI-style messages list (the compressor passes
                a single user message containing the summarization
                prompt — see context_compressor.py:1065).
            max_tokens: Optional cap on summary length. The compressor
                computes this proportionally to the input volume; see
                context_compressor.py:1066.
            model: Override the configured aux model for this call.
                Hermes uses this to fall back from a broken aux model
                to the main one (auxiliary_client.py:910).
            **kwargs: Forwarded to ``chat.completions.create`` — caller
                passes through ``temperature``, etc.

        Returns:
            The full SDK response object. The compressor reads
            ``choices[0].message.content``.
        """
        api_kwargs: dict[str, Any] = {
            "model": model or aux_model,
            "messages": messages,
        }
        if max_tokens is not None:
            api_kwargs["max_tokens"] = max_tokens
        api_kwargs.update(kwargs)
        return _ensure_client().chat.completions.create(**api_kwargs)

    return call_llm


__all__ = ["build_aux_call_llm"]
