# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/redact.py
# Modifications:
#   - Hermes' module is 404 lines covering 30+ vendor token prefixes,
#     Discord mentions, E.164 phone numbers, Telegram bots, JWTs, DB
#     connection strings, URL userinfo, form bodies, and an env-var
#     opt-out switch. The compressor uses ``redact_sensitive_text`` to
#     scrub credentials out of (a) the serialized turns it ships to the
#     aux LLM and (b) the summary the aux LLM writes back.
#   - For v1 we keep the load-bearing classes of secret most likely to
#     show up in agent transcripts: vendor API-key prefixes (sk-, ghp_,
#     AKIA…, etc.), ``Authorization: Bearer …`` headers, JWTs, and
#     ENV-style ``API_KEY=…`` assignments. Discord / phone / DB / form-
#     body redaction don't earn their weight here — they're agent
#     transcripts of an LLM chatting with its owner, not server logs.
#   - Always on. Hermes has an opt-out env var (``HERMES_REDACT_SECRETS``);
#     we drop it because v1 has no use case for raw credentials in the
#     summary path (the summary persists across turns — leaking a key
#     there would be permanent).
"""Regex-based secret redaction for the compressor's summary path.

Tier-2 vendor of Hermes ``redact.py:312`` (``redact_sensitive_text``).
We keep the load-bearing patterns and drop the breadth Hermes needs for
log scrubbing.

Used in two places by the compressor:
  1. Before serializing turns for the aux LLM (so secrets don't leave
     this process at all).
  2. After the aux LLM returns a summary (so a model that ignored the
     "do not echo credentials" instruction can't sneak one through).

Always on — no opt-out env var.
"""

from __future__ import annotations

import re

# Vendor API-key prefixes — subset of Hermes ``redact.py:69-107``.
# Covers the most common LLM/SaaS providers and credential shapes an
# agent might leak via tool output (HTTP responses, error messages).
_PREFIX_PATTERNS: list[str] = [
    r"sk-[A-Za-z0-9_-]{10,}",          # OpenAI / OpenRouter / Anthropic (sk-ant-*)
    r"ghp_[A-Za-z0-9]{10,}",           # GitHub PAT (classic)
    r"github_pat_[A-Za-z0-9_]{10,}",   # GitHub PAT (fine-grained)
    r"gho_[A-Za-z0-9]{10,}",           # GitHub OAuth access token
    r"AIza[A-Za-z0-9_-]{30,}",         # Google API keys
    r"xai-[A-Za-z0-9]{30,}",           # xAI (Grok) API key
    r"hf_[A-Za-z0-9]{10,}",            # HuggingFace token
    r"AKIA[A-Z0-9]{16}",               # AWS Access Key ID
    r"gsk_[A-Za-z0-9]{10,}",           # Groq Cloud API key
    r"npm_[A-Za-z0-9]{10,}",           # npm access token
    r"pypi-[A-Za-z0-9_-]{10,}",        # PyPI API token
]

# Compile one alternation. The lookarounds prevent matching when the key
# is glued to an identifier character (e.g. inside another word).
_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(" + "|".join(_PREFIX_PATTERNS) + r")(?![A-Za-z0-9_-])"
)

# ENV-style assignments: ``OPENAI_API_KEY=…``, ``TOKEN=…``, ``SECRET=…``.
# Mirrors Hermes ``redact.py:109-113``. Substring match on the key name
# so ``LLM_API_KEY``, ``TELEGRAM_BOT_TOKEN``, etc. all match.
_SECRET_ENV_NAMES = r"(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)"
_ENV_ASSIGN_RE = re.compile(
    rf"([A-Z0-9_]{{0,50}}{_SECRET_ENV_NAMES}[A-Z0-9_]{{0,50}})\s*=\s*(['\"]?)(\S+)\2",
)

# Authorization headers — ``Authorization: Bearer …``. Mirrors Hermes
# ``redact.py:122-126``.
_AUTH_HEADER_RE = re.compile(
    r"(Authorization:\s*Bearer\s+)(\S+)",
    re.IGNORECASE,
)

# JWT tokens. Always start with ``eyJ`` (base64-encoded JSON header).
# Hermes ``redact.py:148-151``.
_JWT_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{10,}"
    r"(?:\.[A-Za-z0-9_=-]{4,}){0,2}"
)


def _mask_token(token: str) -> str:
    """Mask a secret value. Mirrors Hermes ``redact.py:238-243``.

    Preserves the leading 6 / trailing 4 characters when the token is
    long enough; otherwise replaces the whole thing with ``***``. The
    18-char floor is conservative — anything shorter than that is
    masked entirely.
    """
    if not token:
        return "***"
    if len(token) < 18:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def redact_sensitive_text(text: str) -> str:
    """Apply all secret-redaction passes to ``text``.

    Safe to call on any string — non-matching input passes through
    unchanged. Mirrors Hermes ``redact.py:312`` (the harness-relevant
    subset).

    The compressor calls this twice per compaction:
      - On every message content / tool-call arg before serializing it
        into the summarizer prompt, so secrets don't leave the process.
      - On the summary text the aux LLM returns, so any echoed
        credential gets stripped before it lands in the persistent
        ``_previous_summary``.
    """
    if text is None:
        return None  # type: ignore[return-value]
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text

    # Known vendor prefixes (sk-, ghp_, etc.).
    text = _PREFIX_RE.sub(lambda m: _mask_token(m.group(1)), text)

    # ENV assignments: API_KEY=<value>.
    def _redact_env(m: re.Match[str]) -> str:
        name, quote, value = m.group(1), m.group(2), m.group(3)
        return f"{name}={quote}{_mask_token(value)}{quote}"
    text = _ENV_ASSIGN_RE.sub(_redact_env, text)

    # Authorization: Bearer <token>.
    text = _AUTH_HEADER_RE.sub(
        lambda m: m.group(1) + _mask_token(m.group(2)),
        text,
    )

    # JWTs.
    text = _JWT_RE.sub(lambda m: _mask_token(m.group(0)), text)

    return text


__all__ = ["redact_sensitive_text"]
