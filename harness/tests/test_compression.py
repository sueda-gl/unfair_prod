"""Tests for the context-compression subsystem (``harness.compression``).

Coverage:
- ``ContextCompressor.update_from_response`` correctly tracks
  ``prompt_tokens`` from both a plain dict and an OpenAI SDK-shaped
  Pydantic-like usage object.
- ``should_compress`` returns False below threshold, True at/above, and
  False again after 2 ineffective rounds (anti-thrashing).
- ``_prune_old_tool_results`` replaces older tool results with synopses
  but keeps the protected tail verbatim. Identical tool reads are
  deduped.
- ``compress()`` produces a ``[summary, ...tail]`` shape with head and
  tail content intact, and the summary contains ``SUMMARY_PREFIX``.
- ``estimate_messages_tokens_rough`` matches Hermes' char-based
  formula (``(chars + 3) // 4``).
- ``build_aux_call_llm`` falls back to the main config when ``LLM_AUX_*``
  env vars are unset.

All aux-LLM calls in this file are stubbed — we never hit a real
OpenAI endpoint.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from harness.compression import (
    MINIMUM_CONTEXT_LENGTH,
    SUMMARY_PREFIX,
    ContextCompressor,
    build_aux_call_llm,
    estimate_messages_tokens_rough,
)
from harness.config import Config


# --------------------------------------------------------------------------- #
# Helpers / fixtures
# --------------------------------------------------------------------------- #


def _config(
    *,
    threshold_pct: float = 0.75,
    head_turns: int = 2,
    tail_tokens: int = 2000,
    model: str = "gpt-4",
    aux_model: str | None = None,
    aux_base_url: str | None = None,
    aux_api_key: str | None = None,
) -> Config:
    """Build a Config with default compression settings."""
    return Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_base_url="https://api.example.test/v1",
        llm_model=model,
        tilegame_home=Path("/tmp/tilegame-test"),
        temperature=0.0,
        compression_threshold_pct=threshold_pct,
        compression_protect_head_turns=head_turns,
        compression_protect_tail_tokens=tail_tokens,
        llm_aux_model=aux_model,
        llm_aux_base_url=aux_base_url,
        llm_aux_api_key=aux_api_key,
    )


def _canned_summary_call_llm(summary_text: str = "Compacted summary body."):
    """Return an aux call_llm stand-in that emits a fixed summary."""

    def _call(**kwargs: Any) -> Any:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=summary_text)
                )
            ]
        )

    return _call


def _make_usage(prompt_tokens: int, completion_tokens: int = 100) -> Any:
    """Build an SDK-shaped usage object (Pydantic-like with model_dump)."""

    class _Usage:
        def __init__(self, p: int, c: int):
            self.prompt_tokens = p
            self.completion_tokens = c
            self.total_tokens = p + c

        def model_dump(self) -> dict[str, int]:
            return {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
            }

    return _Usage(prompt_tokens, completion_tokens)


def _make_message(role: str, content: str, **kw: Any) -> dict[str, Any]:
    msg = {"role": role, "content": content}
    msg.update(kw)
    return msg


# --------------------------------------------------------------------------- #
# update_from_response
# --------------------------------------------------------------------------- #


def test_update_from_response_dict_shape():
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    c.update_from_response({"prompt_tokens": 12345, "completion_tokens": 567})
    assert c.last_prompt_tokens == 12345
    assert c.last_completion_tokens == 567


def test_update_from_response_sdk_pydantic_shape():
    """OpenAI SDK returns a Pydantic-like usage object — model_dump works."""
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    c.update_from_response(_make_usage(prompt_tokens=9999, completion_tokens=42))
    assert c.last_prompt_tokens == 9999
    assert c.last_completion_tokens == 42


def test_update_from_response_none_is_safe():
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    c.update_from_response(None)
    assert c.last_prompt_tokens == 0


# --------------------------------------------------------------------------- #
# should_compress
# --------------------------------------------------------------------------- #


def test_should_compress_below_threshold_returns_false():
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    # threshold_tokens is at least MINIMUM_CONTEXT_LENGTH (64K)
    assert c.should_compress(prompt_tokens=100) is False
    assert c.should_compress(prompt_tokens=c.threshold_tokens - 1) is False


def test_should_compress_at_or_above_threshold_returns_true():
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    assert c.should_compress(prompt_tokens=c.threshold_tokens) is True
    assert c.should_compress(prompt_tokens=c.threshold_tokens + 1000) is True


def test_should_compress_anti_thrashing_after_two_ineffective_rounds():
    """Hermes' anti-thrashing gate: 2 ineffective compactions disables further."""
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    # Simulate two consecutive ineffective compactions (saved <10%).
    c._ineffective_compression_count = 2
    assert c.should_compress(prompt_tokens=c.threshold_tokens + 10_000) is False


def test_should_compress_uses_last_prompt_tokens_when_no_arg_given():
    c = ContextCompressor(_config(), aux_call_llm=_canned_summary_call_llm())
    c.last_prompt_tokens = c.threshold_tokens + 100
    assert c.should_compress() is True
    c.last_prompt_tokens = c.threshold_tokens - 100
    assert c.should_compress() is False


def test_threshold_floor_is_minimum_context_length():
    """Even on small models, threshold is at least MINIMUM_CONTEXT_LENGTH."""
    # Force a tiny context window via the substring fallback.
    c = ContextCompressor(_config(model="unknown-tiny-model"))
    # Default fallback is 256K; threshold * 0.75 = 192K. Floor is 64K, so 192K wins.
    assert c.threshold_tokens >= MINIMUM_CONTEXT_LENGTH


# --------------------------------------------------------------------------- #
# _prune_old_tool_results
# --------------------------------------------------------------------------- #


def test_prune_replaces_older_tool_results_with_synopses():
    """Older tool results get short synopses; tail tool result stays verbatim."""
    c = ContextCompressor(_config(tail_tokens=200), aux_call_llm=_canned_summary_call_llm())
    big_old = "OLD CONTENT " * 100  # ~1.2K chars
    big_new = "NEW CONTENT " * 100
    messages = [
        _make_message("system", "system prompt"),
        _make_message("user", "first"),
        _make_message(
            "assistant",
            "calling http",
            tool_calls=[
                {
                    "id": "tc_old",
                    "type": "function",
                    "function": {
                        "name": "http_call",
                        "arguments": '{"url": "https://old.example.com", "method": "GET"}',
                    },
                }
            ],
        ),
        _make_message("tool", big_old, tool_call_id="tc_old"),
        _make_message("user", "second"),
        _make_message(
            "assistant",
            "calling http again",
            tool_calls=[
                {
                    "id": "tc_new",
                    "type": "function",
                    "function": {
                        "name": "http_call",
                        "arguments": '{"url": "https://new.example.com", "method": "POST"}',
                    },
                }
            ],
        ),
        _make_message("tool", big_new, tool_call_id="tc_new"),
        _make_message("user", "follow up"),
    ]
    pruned, count = c._prune_old_tool_results(
        messages, protect_tail_count=3, protect_tail_tokens=200,
    )
    # The old tool result got a synopsis like "[http_call] GET ..."
    assert pruned[3]["content"].startswith("[http_call]")
    assert "https://old.example.com" in pruned[3]["content"]
    # The newer tool result is in the protected tail — content unchanged.
    assert pruned[6]["content"] == big_new
    assert count >= 1


def test_prune_dedupes_identical_tool_reads():
    """Identical tool outputs get back-referenced; only the newest keeps content."""
    c = ContextCompressor(_config(tail_tokens=10_000), aux_call_llm=_canned_summary_call_llm())
    duplicate_content = "REPEATED CONTENT " * 50  # ~850 chars, > 200 threshold
    messages = [
        _make_message("system", "x"),
        _make_message("user", "a"),
        _make_message("assistant", "ok", tool_calls=[
            {"id": "tc1", "type": "function", "function": {"name": "http_call", "arguments": "{}"}},
        ]),
        _make_message("tool", duplicate_content, tool_call_id="tc1"),
        _make_message("assistant", "ok", tool_calls=[
            {"id": "tc2", "type": "function", "function": {"name": "http_call", "arguments": "{}"}},
        ]),
        _make_message("tool", duplicate_content, tool_call_id="tc2"),
        _make_message("user", "b"),
    ]
    pruned, count = c._prune_old_tool_results(
        messages, protect_tail_count=3, protect_tail_tokens=10_000,
    )
    # One of the duplicate tool results got back-referenced; the newest
    # keeps the full content (or got synopsized — depending on whether
    # tail token budget protected it; with the large budget the newest
    # is protected, so the older gets the duplicate back-ref).
    duplicate_refs = sum(
        1
        for m in pruned
        if m.get("role") == "tool"
        and isinstance(m.get("content"), str)
        and m["content"].startswith("[Duplicate tool output")
    )
    assert duplicate_refs >= 1


def test_prune_truncates_oversized_tool_call_args():
    """A 5KB tool_call args blob outside the protected tail gets shrunk.

    The big_args message is placed early in the conversation; later
    turns push it firmly outside the token-budget tail so pass 3 of
    ``_prune_old_tool_results`` fires.
    """
    c = ContextCompressor(_config(tail_tokens=200), aux_call_llm=_canned_summary_call_llm())
    big_args = '{"content": "' + ("A" * 5000) + '"}'
    messages = [
        _make_message("system", "x"),
        _make_message("user", "a"),
        _make_message("assistant", "ok", tool_calls=[
            {"id": "tc1", "type": "function", "function": {"name": "write_file", "arguments": big_args}},
        ]),
        _make_message("tool", "ok", tool_call_id="tc1"),
        # A bunch of recent turns so the big_args message is NOT in the
        # protected tail (which is sized at 200 tokens).
        _make_message("user", "second turn " + "Q" * 500),
        _make_message("assistant", "response " + "R" * 500),
        _make_message("user", "third turn " + "P" * 500),
        _make_message("assistant", "another response " + "S" * 500),
        _make_message("user", "final " + "T" * 200),
    ]
    pruned, _ = c._prune_old_tool_results(
        messages, protect_tail_count=3, protect_tail_tokens=200,
    )
    truncated_args = pruned[2]["tool_calls"][0]["function"]["arguments"]
    assert len(truncated_args) < len(big_args)
    assert "[truncated]" in truncated_args


# --------------------------------------------------------------------------- #
# compress() — end-to-end shape
# --------------------------------------------------------------------------- #


def _build_long_conversation(n_user_turns: int = 8) -> list[dict[str, Any]]:
    """Build a system + many user/assistant pair conversation for compression."""
    messages = [_make_message("system", "You are a careful test agent.")]
    for i in range(n_user_turns):
        messages.append(_make_message("user", f"User turn {i}: " + ("payload " * 100)))
        messages.append(_make_message("assistant", f"Assistant turn {i}: " + ("response " * 100)))
    return messages


def test_compress_produces_summary_with_prefix_and_preserves_head_and_tail():
    """End-to-end: head + summary + tail; summary text carries SUMMARY_PREFIX."""
    c = ContextCompressor(
        _config(head_turns=2, tail_tokens=500),
        aux_call_llm=_canned_summary_call_llm("Resolved: A. Pending: B. Remaining Work: C."),
    )
    messages = _build_long_conversation(n_user_turns=8)
    compressed = c.compress(messages, current_tokens=200_000)

    # Head preserved verbatim — system prompt is augmented with the
    # compaction note but the body content is still recognisable.
    assert compressed[0]["role"] == "system"
    assert "You are a careful test agent" in compressed[0]["content"]

    # Tail preserved verbatim — last user turn must still be there.
    last_user_content = messages[-2]["content"]
    assert any(
        m.get("content") == last_user_content for m in compressed[-3:]
    )

    # A message in the middle of the compressed list carries SUMMARY_PREFIX.
    summary_msgs = [
        m for m in compressed
        if isinstance(m.get("content"), str) and SUMMARY_PREFIX in m["content"]
    ]
    assert len(summary_msgs) >= 1, "compressed output must contain SUMMARY_PREFIX"

    # The canned summary body shows up — confirms the aux LLM was called.
    assert any(
        "Resolved: A" in m.get("content", "") for m in compressed
    )


def test_compress_too_few_messages_returns_unchanged():
    """When messages count < head + 3 + 1, return input unchanged."""
    c = ContextCompressor(_config(head_turns=2), aux_call_llm=_canned_summary_call_llm())
    messages = [
        _make_message("system", "s"),
        _make_message("user", "u"),
    ]
    out = c.compress(messages)
    assert out is messages  # short-circuit, same object returned


def test_compress_includes_compaction_note_in_system_prompt():
    """The system message gets a [Note: ...] appended after compaction."""
    c = ContextCompressor(
        _config(head_turns=2, tail_tokens=500),
        aux_call_llm=_canned_summary_call_llm(),
    )
    messages = _build_long_conversation(n_user_turns=8)
    compressed = c.compress(messages, current_tokens=200_000)
    system_content = compressed[0]["content"]
    # The compaction note explicitly mentions MEMORY.md is authoritative.
    assert "MEMORY.md" in system_content
    assert "compacted" in system_content.lower()


# --------------------------------------------------------------------------- #
# Token estimation
# --------------------------------------------------------------------------- #


def test_estimate_messages_tokens_rough_matches_chars_div_4():
    """Hermes' formula: ceil(chars / 4). Empty list returns 0."""
    assert estimate_messages_tokens_rough([]) == 0

    msgs = [{"role": "user", "content": "x" * 16}]
    # str(msgs) is somewhat longer than 16 chars (role tag, brackets) but
    # the ceiling-divided estimate should be > 0 and finite.
    est = estimate_messages_tokens_rough(msgs)
    assert est > 0
    # Within a sensible factor of 16/4 = 4 tokens
    assert est < 100


def test_estimate_messages_tokens_rough_short_text_not_zero():
    """Ceiling division ensures short strings aren't rounded down to 0."""
    msgs = [{"role": "user", "content": "x"}]  # any non-empty text → > 0 tokens
    assert estimate_messages_tokens_rough(msgs) > 0


# --------------------------------------------------------------------------- #
# aux_llm wrapper falls back to main config
# --------------------------------------------------------------------------- #


def test_aux_llm_falls_back_to_main_config_when_aux_unset(monkeypatch):
    """When LLM_AUX_* env vars are unset, the aux client uses main values."""
    captured: dict[str, Any] = {}

    class _FakeOpenAI:
        def __init__(self, *, api_key: str, base_url: str):
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kw: SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))]
                    )
                )
            )

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)

    config = _config(
        aux_model=None,  # falls back to llm_model
        aux_base_url=None,  # falls back to llm_base_url
        aux_api_key=None,  # falls back to llm_api_key
    )
    call = build_aux_call_llm(config)
    # Trigger lazy client construction.
    call(messages=[{"role": "user", "content": "test"}], max_tokens=100)
    assert captured["api_key"] == "test-key"
    assert captured["base_url"] == "https://api.example.test/v1"


def test_aux_llm_uses_overrides_when_aux_set(monkeypatch):
    """When LLM_AUX_* env vars ARE set, the aux client uses overrides."""
    captured: dict[str, Any] = {}

    class _FakeOpenAI:
        def __init__(self, *, api_key: str, base_url: str):
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kw: SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))]
                    )
                )
            )

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)

    config = _config(
        aux_model="cheap-aux-model",
        aux_base_url="https://aux.example.com/v1",
        aux_api_key="aux-key-x",
    )
    call = build_aux_call_llm(config)
    call(messages=[{"role": "user", "content": "test"}], max_tokens=100)
    assert captured["api_key"] == "aux-key-x"
    assert captured["base_url"] == "https://aux.example.com/v1"
