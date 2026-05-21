# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/hermes_cli/auth.py
# Modifications:
#   - We do NOT vendor Hermes' PROVIDER_REGISTRY / OAuth machinery (auth.py is
#     ~7200 lines). Per ADR-006 we use a flat env-driven config: one provider
#     per process, configured via .env (LLM_PROVIDER / LLM_API_KEY /
#     LLM_BASE_URL / LLM_MODEL). Provider name is a logging label only.
#   - Tier-3 (new code mirroring Hermes' approach): same OpenAI-compatible
#     transport contract, no registry.
"""Configuration loader for the tilegame-harness.

Reads ``.env`` once via :mod:`python-dotenv`, validates the required keys,
and exposes a frozen :class:`Config` object. Construction is the only
side-effecting moment; subsequent reads are pure.

Per ADR-006: one provider per process, no provider registry. The provider
name is a label for logs; transport is always OpenAI-compatible via
``LLM_BASE_URL``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Sentinel for missing-API-key error pointing at the example file.
_ENV_EXAMPLE = ".env.example"

# OpenAI's public endpoint — used when LLM_BASE_URL is unset so that a bare
# .env with only LLM_API_KEY + LLM_MODEL still works.
_DEFAULT_BASE_URL = "https://api.openai.com/v1"


@dataclass(frozen=True)
class Config:
    """Process-wide config snapshot. Immutable once loaded.

    Attributes:
        llm_provider: Free-form label for logs (e.g. ``openai``, ``nous``,
            ``openrouter``). The transport is always OpenAI-compatible.
        llm_api_key: API key. Required — empty raises a clear error.
        llm_base_url: Base URL for the OpenAI-compatible endpoint.
        llm_model: Model slug passed to ``chat.completions.create``.
        tilegame_home: Harness home directory (``~/.tilegame`` by default).
        temperature: Default sampling temperature; overridable per-call.
        log_prompts: When True, the full assembled system prompt is logged
            at DEBUG. Default False — memory blocks may contain sensitive
            owner info.
        allowed_hosts: List of regex patterns (as raw strings). The
            Phase-2 ``http_call`` tool will compile these lazily and reject
            any URL that doesn't match. Default empty list — ``http_call``
            rejects everything until this is set. Loaded from
            ``LLM_ALLOWED_HOSTS`` env var as a comma-separated list.
        llm_aux_model: Cheap/fast model used by the context compressor
            to summarize middle turns. Defaults to ``None`` →
            :class:`harness.compression.ContextCompressor` falls back to
            ``llm_model``. Read from ``LLM_AUX_MODEL``.
        llm_aux_base_url: Base URL for the aux endpoint. Defaults to
            ``None`` → falls back to ``llm_base_url``. Read from
            ``LLM_AUX_BASE_URL``.
        llm_aux_api_key: API key for the aux endpoint. Defaults to
            ``None`` → falls back to ``llm_api_key``. Read from
            ``LLM_AUX_API_KEY``.
        compression_threshold_pct: Fraction of model context length at
            which compression fires. Default 0.75 — Hermes uses 0.50
            for `ContextEngine.threshold_percent` but recommends 0.75
            for plugin engines and turn-based runtimes. Read from
            ``COMPRESSION_THRESHOLD_PCT``.
        compression_protect_head_turns: Number of non-system head turns
            always preserved verbatim during compression. Default 2.
            Read from ``COMPRESSION_PROTECT_HEAD_TURNS``.
        compression_protect_tail_tokens: Approximate token budget for
            the protected tail. Default 2000. Read from
            ``COMPRESSION_PROTECT_TAIL_TOKENS``.
        game_base_url: Origin (scheme + host[:port]) of the game server.
            Used by :func:`harness.tools.http_tool.register_http_tool` to
            decide which outbound URLs get a ``Authorization: Bearer
            <game_token>`` header automatically attached. Read from
            ``GAME_BASE_URL`` env var. Default ``http://127.0.0.1:3000``
            — matches the local-dev game server. URLs whose
            ``scheme+netloc`` (per :func:`urllib.parse.urlsplit`) don't
            match this origin are NOT auth-decorated. See contract §9.
        env_path: Where the config was loaded from (debugging aid).
    """

    llm_provider: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    tilegame_home: Path
    temperature: float = 0.7
    log_prompts: bool = False
    allowed_hosts: list[str] = field(default_factory=list)
    llm_aux_model: str | None = None
    llm_aux_base_url: str | None = None
    llm_aux_api_key: str | None = None
    compression_threshold_pct: float = 0.75
    compression_protect_head_turns: int = 2
    compression_protect_tail_tokens: int = 2000
    game_base_url: str = "http://127.0.0.1:3000"
    env_path: Path | None = field(default=None, compare=False, repr=False)

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> Config:
        """Load a config from environment variables, sourcing ``.env`` first.

        Args:
            env_path: Optional explicit ``.env`` path. When None,
                :func:`dotenv.load_dotenv` searches the current directory and
                parents.

        Raises:
            ValueError: If ``LLM_API_KEY`` or ``LLM_MODEL`` is missing.
        """
        if env_path is not None:
            load_dotenv(env_path, override=False)
            loaded_from: Path | None = env_path
        else:
            # find_dotenv() searches cwd + parents; override=False means
            # process env wins over .env (lets tests monkeypatch around the file).
            load_dotenv(override=False)
            loaded_from = None

        api_key = _read("LLM_API_KEY")
        if not api_key:
            raise ValueError(
                f"LLM_API_KEY is required but missing. "
                f"Copy {_ENV_EXAMPLE} to .env and fill in your API key."
            )

        model = _read("LLM_MODEL")
        if not model:
            raise ValueError(
                f"LLM_MODEL is required but missing. "
                f"Copy {_ENV_EXAMPLE} to .env and set LLM_MODEL "
                "(e.g. ``gpt-4o-mini``)."
            )

        provider = _read("LLM_PROVIDER") or "openai"
        base_url = _read("LLM_BASE_URL") or _DEFAULT_BASE_URL
        home_str = _read("TILEGAME_HOME")
        home = Path(home_str).expanduser() if home_str else Path.home() / ".tilegame"
        allowed_hosts = _split_csv(_read("LLM_ALLOWED_HOSTS"))

        # Aux LLM (cheap summarization endpoint for context compression).
        # None means "fall back to the main LLM_* values" — see
        # :func:`harness.compression.aux_llm.build_aux_call_llm`.
        aux_model = _read("LLM_AUX_MODEL") or None
        aux_base_url = _read("LLM_AUX_BASE_URL") or None
        aux_api_key = _read("LLM_AUX_API_KEY") or None

        # Compression knobs. Defaults match the dataclass defaults — see
        # :class:`harness.compression.ContextCompressor`.
        threshold_pct_str = _read("COMPRESSION_THRESHOLD_PCT")
        threshold_pct = float(threshold_pct_str) if threshold_pct_str else 0.75
        head_turns_str = _read("COMPRESSION_PROTECT_HEAD_TURNS")
        head_turns = int(head_turns_str) if head_turns_str else 2
        tail_tokens_str = _read("COMPRESSION_PROTECT_TAIL_TOKENS")
        tail_tokens = int(tail_tokens_str) if tail_tokens_str else 2000

        # Game server origin — http_call attaches the agent's Bearer token
        # automatically when the outbound URL matches this origin. Default
        # is the local-dev game (Layer 2 contract §9).
        game_base_url = _read("GAME_BASE_URL") or "http://127.0.0.1:3000"

        return cls(
            llm_provider=provider,
            llm_api_key=api_key,
            llm_base_url=base_url,
            llm_model=model,
            tilegame_home=home,
            allowed_hosts=allowed_hosts,
            llm_aux_model=aux_model,
            llm_aux_base_url=aux_base_url,
            llm_aux_api_key=aux_api_key,
            compression_threshold_pct=threshold_pct,
            compression_protect_head_turns=head_turns,
            compression_protect_tail_tokens=tail_tokens,
            game_base_url=game_base_url,
            env_path=loaded_from,
        )


def _read(key: str) -> str:
    """Read an env var, treating empty/whitespace as missing."""
    return os.environ.get(key, "").strip()


def _split_csv(raw: str) -> list[str]:
    """Split a comma-separated env var into a list of trimmed entries.

    Returns ``[]`` for empty / whitespace-only input. Empty entries
    between commas are dropped so ``"a,,b"`` becomes ``["a", "b"]``.
    Regexes are NOT compiled here — the consumer (``http_call``) compiles
    lazily so a bad pattern surfaces at the use site rather than at
    config load.
    """
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]
