# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/model_metadata.py
# Modifications:
#   - Hermes' module is 1,800+ lines of provider-specific probing
#     (Anthropic /v1/models, OpenRouter live API, Bedrock static table,
#     Ollama /api/show, models.dev registry, Nous portal reconciliation,
#     Codex OAuth caps, AWS region routing, persistent on-disk cache).
#   - For the harness we keep only the load-bearing pieces the compressor
#     uses: ``MINIMUM_CONTEXT_LENGTH``, ``_CHARS_PER_TOKEN``, the
#     char-based ``estimate_messages_tokens_rough``, and a flat-table
#     ``get_model_context_length`` that does substring matching against
#     the same ``DEFAULT_CONTEXT_LENGTHS`` keys. No probing, no caching.
#   - We don't add tiktoken — Hermes also has a char-based fallback and
#     pyproject.toml deliberately keeps the dep list minimal.
"""Model context-length and token-estimation helpers for the compressor.

Tier-2 vendor from Hermes' ``model_metadata.py``. Two reasons we keep
this module thin:

1. The compressor only needs three things: a token-count estimate for a
   message list, a per-model context-window number, and a floor below
   which compression makes no sense.
2. Hermes' multi-provider probing (live ``/v1/models`` calls, models.dev
   registry, Bedrock static tables, OpenRouter live API, persistent
   on-disk cache) does not earn its weight in the harness: per ADR-006
   the harness has one provider per process, configured via ``.env``.

The char-based ``estimate_messages_tokens_rough`` mirrors Hermes
``model_metadata.py:1730-1744`` exactly, minus the image-token branch
(images aren't a v1 concern). The fallback table is a subset of
Hermes' ``DEFAULT_CONTEXT_LENGTHS`` (``model_metadata.py:139-249``) —
substring-keyed, longest-first.
"""

from __future__ import annotations

from typing import Any

# Char-per-token conversion factor used throughout the compressor.
# Matches Hermes ``context_compressor.py:65`` and the ``+ 3) // 4``
# ceiling division in ``model_metadata.py:1727``. Ceiling-divide so
# very short strings don't estimate as zero tokens.
_CHARS_PER_TOKEN = 4

# Minimum context length we consider usable for compression. Below this
# the compressor would constantly fire on small turns. Mirrors Hermes
# ``model_metadata.py:133`` (``MINIMUM_CONTEXT_LENGTH = 64_000``).
MINIMUM_CONTEXT_LENGTH = 64_000

# Default fallback when the model name doesn't match any entry below.
# Hermes uses 256K (``model_metadata.py:128``: first entry in
# ``CONTEXT_PROBE_TIERS``). We keep the same value so the threshold
# math behaves identically.
_DEFAULT_FALLBACK_CONTEXT = 256_000

# Substring-keyed table of model -> context-window length. Mirrors
# Hermes ``model_metadata.py:139-249`` for the providers we expect
# the harness to use (per ADR-006). Lookup is longest-key-first
# substring match — same algorithm Hermes uses in its hardcoded
# fallback branch.
DEFAULT_CONTEXT_LENGTHS: dict[str, int] = {
    # Anthropic Claude 4.6 / 4.7 (1M context) — bare IDs only.
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4.7": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-opus-4.6": 1_000_000,
    "claude-sonnet-4.6": 1_000_000,
    "claude": 200_000,  # older Claude (sonnet-4, opus-3, etc.)
    # OpenAI GPT-5 family.
    "gpt-5.5": 1_050_000,
    "gpt-5.4-nano": 400_000,
    "gpt-5.4-mini": 400_000,
    "gpt-5.4": 1_050_000,
    "gpt-5.1-chat": 128_000,
    "gpt-5": 400_000,
    "gpt-4.1": 1_047_576,
    "gpt-4": 128_000,
    # Google.
    "gemini": 1_048_576,
    "gemma-4": 256_000,
    "gemma-3": 131_072,
    "gemma": 8_192,
    # DeepSeek.
    "deepseek-v4-pro": 1_000_000,
    "deepseek-v4-flash": 1_000_000,
    "deepseek-chat": 1_000_000,
    "deepseek-reasoner": 1_000_000,
    "deepseek": 128_000,
    # Meta Llama.
    "llama": 131_072,
    # Qwen.
    "qwen3.6-plus": 1_048_576,
    "qwen3-coder-plus": 1_000_000,
    "qwen3-coder": 262_144,
    "qwen": 131_072,
    # Kimi / Moonshot.
    "kimi": 262_144,
    # xAI Grok (subset of Hermes' more elaborate table).
    "grok-4.3": 1_000_000,
    "grok-4": 256_000,
    "grok-3": 131_072,
    "grok": 131_072,
}


def get_model_context_length(
    model: str,
    *,
    config_context_length: int | None = None,
) -> int:
    """Resolve the context window (in tokens) for a model name.

    Resolution order:
      1. Explicit ``config_context_length`` override — caller knows best.
      2. Longest-substring match against :data:`DEFAULT_CONTEXT_LENGTHS`.
      3. Fallback to :data:`_DEFAULT_FALLBACK_CONTEXT` (256K).

    Mirrors Hermes ``model_metadata.py:1429-1460`` resolution order
    minus the probing steps (cache lookup, /models probes, OpenRouter
    live API, models.dev, etc.) — those don't apply to the harness's
    single-provider-per-process design (ADR-006). The caller can always
    pass ``config_context_length`` explicitly when the .env-configured
    model has an unusual window.
    """
    if config_context_length is not None and config_context_length > 0:
        return int(config_context_length)

    if not model:
        return _DEFAULT_FALLBACK_CONTEXT

    name = model.strip().lower()
    # Longest-key-first substring match — matches Hermes' fallback branch
    # (model_metadata.py uses sorted-by-key-length lookup in its hardcoded
    # default block).
    for key in sorted(DEFAULT_CONTEXT_LENGTHS, key=len, reverse=True):
        if key.lower() in name:
            return DEFAULT_CONTEXT_LENGTHS[key]

    return _DEFAULT_FALLBACK_CONTEXT


def estimate_messages_tokens_rough(messages: list[dict[str, Any]]) -> int:
    """Rough char-based token estimate for an OpenAI-style messages list.

    Vendored from Hermes ``model_metadata.py:1730-1744``. Uses
    ceiling-division so short turns aren't rounded down to zero tokens
    (which would systematically undercount when many small tool results
    are present).

    Image-content estimation is dropped — Hermes counts image parts at a
    flat 1500 tokens each (model_metadata.py:1738) but v1 doesn't ship
    image-handling, so we keep the estimator simple. If/when images land
    the image branch should be ported alongside.
    """
    total_chars = 0
    for msg in messages:
        total_chars += _estimate_message_chars(msg)
    return (total_chars + 3) // _CHARS_PER_TOKEN


def _estimate_message_chars(msg: dict[str, Any]) -> int:
    """Char count for one message, ignoring base64 image payloads.

    Mirrors Hermes ``model_metadata.py:1773-1803`` but image stripping is
    a no-op for us — multimodal content lists are passed through
    str-coerced as-is. v1 doesn't accept image attachments.
    """
    if not isinstance(msg, dict):
        return len(str(msg))
    return len(str(msg))


__all__ = [
    "MINIMUM_CONTEXT_LENGTH",
    "_CHARS_PER_TOKEN",
    "get_model_context_length",
    "estimate_messages_tokens_rough",
    "DEFAULT_CONTEXT_LENGTHS",
]
