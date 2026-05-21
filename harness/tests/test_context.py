"""Tests for context-builder: harness.config, harness.llm, harness.prompt.

Coverage:
- Config loads from a fixture .env, picks up env-var overrides, and raises
  a clear error when LLM_API_KEY / LLM_MODEL is missing. Config.allowed_hosts
  splits a comma-separated LLM_ALLOWED_HOSTS env var.
- SOULLoader reads the per-agent SOUL.md verbatim and raises a clear error
  when missing.
- PromptBuilder assembles all sections in the documented order (identity →
  guidelines → skills → memory → trigger), and the section markers are
  consistent ``## <Section>`` headers. Phase 2: skills carry a
  ``### {name} (v{version})`` sub-header. End-to-end SkillRegistry →
  PromptBuilder wiring is verified with a fixture skill.
- PromptBuilder reads the frozen ``_system_prompt_snapshot`` from
  MemoryStore — so mid-session writes do NOT appear in the prompt within
  the same session (this is what makes the prefix cache stable).
- LLMClient initializes without making API calls; classify_error buckets
  exceptions correctly; Phase 2: ``complete_streaming`` yields chunks
  from the SDK with before-first-delta retry on transient errors.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.config import Config
from harness.llm import LLMClient, classify_error, jittered_backoff
from harness.memory import MemoryStore
from harness.prompt import (
    GENERAL_GUIDELINES,
    STANDING_GOAL,
    PromptBuilder,
    SOULLoader,
    StrategyLoader,
)
from harness.skills import FilesystemSkillLoader, Skill, SkillRegistry

FIXTURES_DIR = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def tilegame_home(tmp_path: Path, monkeypatch) -> Path:
    """Point TILEGAME_HOME at a fresh tmp dir for the duration of the test."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def soul_md(tilegame_home: Path) -> Path:
    """Write a SOUL.md for agent 'alex' and return its path."""
    soul_path = tilegame_home / "agents" / "alex" / "SOUL.md"
    soul_path.parent.mkdir(parents=True, exist_ok=True)
    soul_path.write_text(
        (FIXTURES_DIR / "SOUL.example.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return soul_path


@pytest.fixture
def memory_store(tilegame_home: Path) -> MemoryStore:
    """A MemoryStore for agent 'alex' with the snapshot loaded."""
    s = MemoryStore(agent_id="alex")
    s.load_from_disk()
    return s


@pytest.fixture
def strategy_md(tilegame_home: Path) -> Path:
    """Write a STRATEGY.md for agent 'alex' and return its path."""
    strategy_path = tilegame_home / "agents" / "alex" / "STRATEGY.md"
    strategy_path.parent.mkdir(parents=True, exist_ok=True)
    strategy_path.write_text(
        (FIXTURES_DIR / "STRATEGY.example.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return strategy_path


@pytest.fixture
def clean_env(monkeypatch) -> None:
    """Strip LLM_* / TILEGAME_HOME and disable dotenv search-up.

    ``Config.from_env()`` calls ``load_dotenv()`` which walks up from
    ``harness/config.py`` and would find a real ``.env`` at the project
    root during local development. For unit tests we want the env we
    explicitly set via monkeypatch, nothing else — so we no-op
    ``load_dotenv`` inside the config module.
    """
    import harness.config as _config

    for key in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "TILEGAME_HOME",
        "LLM_ALLOWED_HOSTS",
        "GAME_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    real_load_dotenv = _config.load_dotenv

    def _no_search_up(*args, **kwargs):
        # Tests that pass an explicit path through Config.from_env(env_path=...)
        # still need real dotenv loading. Only neuter the search-up case
        # (no positional path, no dotenv_path kwarg).
        if args or kwargs.get("dotenv_path"):
            return real_load_dotenv(*args, **kwargs)
        return False

    monkeypatch.setattr(_config, "load_dotenv", _no_search_up)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_config_loads_from_env_path(clean_env, tmp_path: Path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "LLM_PROVIDER=test-provider\n"
        "LLM_API_KEY=sk-test-12345\n"
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-model\n",
        encoding="utf-8",
    )
    cfg = Config.from_env(env_path)
    assert cfg.llm_provider == "test-provider"
    assert cfg.llm_api_key == "sk-test-12345"
    assert cfg.llm_base_url == "https://example.invalid/v1"
    assert cfg.llm_model == "test-model"


def test_config_from_fixture_env_file(clean_env):
    cfg = Config.from_env(FIXTURES_DIR / ".env.test")
    assert cfg.llm_api_key == "sk-test-fixture-12345"
    assert cfg.llm_model == "test-model"
    assert cfg.llm_provider == "test-provider"


def test_config_env_overrides_take_precedence(clean_env, monkeypatch):
    # When the var is already in os.environ, dotenv should not override it.
    monkeypatch.setenv("LLM_API_KEY", "sk-from-env")
    monkeypatch.setenv("LLM_MODEL", "model-from-env")
    cfg = Config.from_env(FIXTURES_DIR / ".env.test")
    assert cfg.llm_api_key == "sk-from-env"
    assert cfg.llm_model == "model-from-env"


def test_config_defaults_when_optional_keys_missing(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    cfg = Config.from_env()
    # LLM_PROVIDER missing -> defaults to "openai".
    assert cfg.llm_provider == "openai"
    # LLM_BASE_URL missing -> defaults to OpenAI's URL.
    assert cfg.llm_base_url == "https://api.openai.com/v1"
    # TILEGAME_HOME missing -> defaults to ~/.tilegame.
    assert cfg.tilegame_home == Path.home() / ".tilegame"


def test_config_raises_on_missing_api_key(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "m")
    with pytest.raises(ValueError) as excinfo:
        Config.from_env()
    msg = str(excinfo.value)
    assert "LLM_API_KEY" in msg
    assert ".env.example" in msg


def test_config_raises_on_missing_model(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    with pytest.raises(ValueError) as excinfo:
        Config.from_env()
    assert "LLM_MODEL" in str(excinfo.value)


def test_config_raises_on_whitespace_only_api_key(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "   ")
    monkeypatch.setenv("LLM_MODEL", "m")
    with pytest.raises(ValueError):
        Config.from_env()


def test_config_tilegame_home_expands_user(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("TILEGAME_HOME", "~/custom-tg")
    cfg = Config.from_env()
    assert cfg.tilegame_home == Path.home() / "custom-tg"


def test_config_is_frozen(clean_env, monkeypatch):
    """frozen=True dataclasses raise FrozenInstanceError on attribute writes."""
    import dataclasses

    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    cfg = Config.from_env()
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.llm_model = "different"  # type: ignore[misc]


def test_config_allowed_hosts_defaults_empty(clean_env, monkeypatch):
    """LLM_ALLOWED_HOSTS unset → empty list (http_call rejects everything by default)."""
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    cfg = Config.from_env()
    assert cfg.allowed_hosts == []


def test_config_allowed_hosts_splits_csv(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv(
        "LLM_ALLOWED_HOSTS",
        r"^https?://localhost(:\d+)?(/|$),^https://game\.example\.com/",
    )
    cfg = Config.from_env()
    assert cfg.allowed_hosts == [
        r"^https?://localhost(:\d+)?(/|$)",
        r"^https://game\.example\.com/",
    ]


def test_config_allowed_hosts_trims_whitespace_and_drops_empty(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_ALLOWED_HOSTS", " ^a$ , , ^b$ ,")
    cfg = Config.from_env()
    assert cfg.allowed_hosts == ["^a$", "^b$"]


def test_config_allowed_hosts_single_pattern(clean_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_ALLOWED_HOSTS", "^https://only\\.example/")
    cfg = Config.from_env()
    assert cfg.allowed_hosts == [r"^https://only\.example/"]


def test_config_allowed_hosts_not_compiled_at_load(clean_env, monkeypatch):
    """A bad regex is stored as-is — compilation is the consumer's job (http_call)."""
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    # An unbalanced parenthesis would blow up re.compile but must not raise here.
    monkeypatch.setenv("LLM_ALLOWED_HOSTS", "^https?://(broken")
    cfg = Config.from_env()
    assert cfg.allowed_hosts == ["^https?://(broken"]


def test_config_game_base_url_defaults_to_local_dev(clean_env, monkeypatch):
    """GAME_BASE_URL unset → defaults to http://127.0.0.1:3000 (Layer 2 contract §9)."""
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    cfg = Config.from_env()
    assert cfg.game_base_url == "http://127.0.0.1:3000"


def test_config_game_base_url_loads_from_env(clean_env, monkeypatch):
    """GAME_BASE_URL env var is read verbatim, no normalization."""
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("GAME_BASE_URL", "https://game.example.com:8443")
    cfg = Config.from_env()
    assert cfg.game_base_url == "https://game.example.com:8443"


# --------------------------------------------------------------------------- #
# SOULLoader
# --------------------------------------------------------------------------- #


def test_soul_loader_requires_agent_id():
    with pytest.raises(ValueError):
        SOULLoader(agent_id="")


def test_soul_loader_reads_soul_md(soul_md: Path):
    loader = SOULLoader(agent_id="alex")
    content = loader.load()
    assert "You are Alex" in content
    # Verbatim — leading/trailing structure preserved.
    assert content.startswith("# Alex")


def test_soul_loader_does_not_normalize(tilegame_home: Path):
    """SOUL.md content is returned byte-for-byte (no normalization, no truncation)."""
    soul_path = tilegame_home / "agents" / "alex" / "SOUL.md"
    soul_path.parent.mkdir(parents=True, exist_ok=True)
    raw = "ALL CAPS RANT.\n\n   indented stuff   \n\n!!!\n"
    soul_path.write_text(raw, encoding="utf-8")
    assert SOULLoader("alex").load() == raw


def test_soul_loader_raises_when_missing(tilegame_home: Path):
    with pytest.raises(FileNotFoundError) as excinfo:
        SOULLoader(agent_id="ghost").load()
    msg = str(excinfo.value)
    assert "SOUL.md" in msg
    assert "ghost" in msg


def test_soul_loader_path_method(tilegame_home: Path):
    """Tests can introspect the resolved path."""
    p = SOULLoader("alex").path()
    assert p == tilegame_home / "agents" / "alex" / "SOUL.md"


# --------------------------------------------------------------------------- #
# PromptBuilder — section assembly + ordering
# --------------------------------------------------------------------------- #


def test_prompt_builder_requires_agent_id(memory_store: MemoryStore):
    with pytest.raises(ValueError):
        PromptBuilder(agent_id="", memory_store=memory_store)


def test_prompt_builder_emits_all_sections_in_order(
    soul_md: Path, memory_store: MemoryStore
):
    # Add memory entries so the memory section is non-empty.
    memory_store.add("memory", "Owner prefers concise replies.")
    memory_store.add("user", "Owner is in Pacific timezone.")
    # Re-load to refresh the frozen snapshot — the builder reads the snapshot,
    # not the live entries.
    memory_store.load_from_disk()

    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build({"type": "heartbeat"})

    # All mandatory sections present (skills + strategy are optional in
    # this fixture: skills empty by default, strategy_md fixture not used).
    assert "## Identity" in prompt
    assert "## General guidelines" in prompt
    assert "## Standing goal" in prompt
    assert "## Memory" in prompt
    assert "## Trigger context" in prompt

    # Order check — find the position of each header marker.
    positions = {
        section: prompt.index(section)
        for section in (
            "## Identity",
            "## General guidelines",
            "## Standing goal",
            "## Memory",
            "## Trigger context",
        )
    }
    assert (
        positions["## Identity"]
        < positions["## General guidelines"]
        < positions["## Standing goal"]
        < positions["## Memory"]
        < positions["## Trigger context"]
    )


def test_prompt_builder_includes_soul_content(soul_md: Path, memory_store: MemoryStore):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "You are Alex" in prompt


def test_prompt_builder_includes_general_guidelines(soul_md: Path, memory_store: MemoryStore):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    # Pick a phrase that should never change in v1.
    assert "tile-eating game" in prompt
    # And the constant itself is exported for inspection.
    assert GENERAL_GUIDELINES.strip()[:40] in prompt


def test_prompt_builder_skips_skills_section_when_none_loaded(
    soul_md: Path, memory_store: MemoryStore
):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store, loaded_skills=[])
    prompt = builder.build()
    assert "## Skills" not in prompt


def test_prompt_builder_renders_skills_when_provided(
    soul_md: Path, memory_store: MemoryStore
):
    class _StubSkill:
        def __init__(self, content: str):
            self.content = content

    skills = [_StubSkill("Skill A body"), _StubSkill("Skill B body")]
    builder = PromptBuilder(
        agent_id="alex", memory_store=memory_store, loaded_skills=skills
    )
    prompt = builder.build()
    assert "## Skills" in prompt
    assert "Skill A body" in prompt
    assert "Skill B body" in prompt
    # The separator between skills is consistent so the LLM can navigate.
    assert "---" in prompt.split("## Skills")[1]


def test_prompt_builder_renders_skill_name_and_version_header(
    soul_md: Path, memory_store: MemoryStore
):
    """Phase 2: typed Skill objects get a ``### {name} (v{version})`` sub-header."""
    skills = [
        Skill(
            name="tilegame-strategy",
            version="1.0.0",
            description="d",
            content="Eat the high-value tiles.",
        ),
        Skill(
            name="peer-diplomacy",
            version="0.2.1",
            description="d",
            content="Trade only with neighbors.",
        ),
    ]
    builder = PromptBuilder(
        agent_id="alex", memory_store=memory_store, loaded_skills=skills
    )
    prompt = builder.build()
    assert "## Skills" in prompt
    assert "### tilegame-strategy (v1.0.0)" in prompt
    assert "### peer-diplomacy (v0.2.1)" in prompt
    assert "Eat the high-value tiles." in prompt
    assert "Trade only with neighbors." in prompt
    # The version sub-header sits inside the Skills section, not before it.
    skills_block = prompt.split("## Skills", 1)[1]
    assert "### tilegame-strategy (v1.0.0)" in skills_block


def test_prompt_builder_end_to_end_skill_registry(
    soul_md: Path, memory_store: MemoryStore
):
    """SkillRegistry → PromptBuilder: fixture skill round-trips into the prompt.

    This is the Phase-2 contract test: skill-builder produces typed
    :class:`Skill` objects via :meth:`SkillRegistry.list_loaded`, and
    PromptBuilder injects the skill's ``content`` body under a
    ``## Skills`` section with a per-skill ``### {name} (v{version})``
    sub-header.
    """
    fixture_dir = FIXTURES_DIR / "skills" / "example"
    registry = SkillRegistry(filesystem_loader=FilesystemSkillLoader())
    registry.load_skill("alex", fixture_dir)
    skills = registry.list_loaded("alex")
    assert len(skills) == 1
    assert skills[0].name == "tilegame-strategy"
    assert skills[0].version == "1.0.0"

    builder = PromptBuilder(
        agent_id="alex", memory_store=memory_store, loaded_skills=skills
    )
    prompt = builder.build({"type": "heartbeat"})

    # The Skills section sits between General guidelines and Trigger
    # context per the documented order.
    positions = {
        section: prompt.index(section)
        for section in (
            "## General guidelines",
            "## Skills",
            "## Trigger context",
        )
    }
    assert (
        positions["## General guidelines"]
        < positions["## Skills"]
        < positions["## Trigger context"]
    )
    # Verbatim skill content appears under the Skills section.
    assert "### tilegame-strategy (v1.0.0)" in prompt
    # The body of the fixture SKILL.md.
    assert "# Tilegame Strategy" in prompt
    assert "tile-eating game" in prompt


def test_prompt_builder_omits_memory_section_when_empty(
    soul_md: Path, memory_store: MemoryStore
):
    """Fresh store with no entries → no Memory section."""
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "## Memory" not in prompt


def test_prompt_builder_omits_trigger_section_when_no_context(
    soul_md: Path, memory_store: MemoryStore
):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "## Trigger context" not in prompt
    prompt2 = builder.build({})
    assert "## Trigger context" not in prompt2


def test_prompt_builder_renders_trigger_context_keys(
    soul_md: Path, memory_store: MemoryStore
):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build({"type": "owner_message", "from": "sam", "content": "hi"})
    assert "## Trigger context" in prompt
    assert "Trigger: owner_message" in prompt
    assert "from: sam" in prompt
    assert "content: hi" in prompt


def test_prompt_builder_reads_frozen_snapshot_not_live_entries(
    soul_md: Path, memory_store: MemoryStore
):
    """Mid-session writes do NOT appear in the prompt — that's the prefix cache contract."""
    # Initial load captures an empty snapshot.
    assert memory_store._system_prompt_snapshot == {"memory": "", "user": ""}

    # Write a new entry — live state updates but the snapshot does not.
    memory_store.add("memory", "MID-SESSION-WRITE")
    assert memory_store._system_prompt_snapshot["memory"] == ""

    # Builder reads the snapshot, so the prompt has NO memory section.
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "MID-SESSION-WRITE" not in prompt
    assert "## Memory" not in prompt

    # Reload refreshes the snapshot — now the new entry appears.
    memory_store.load_from_disk()
    prompt = PromptBuilder(agent_id="alex", memory_store=memory_store).build()
    assert "MID-SESSION-WRITE" in prompt
    assert "## Memory" in prompt


def test_prompt_builder_raises_if_soul_missing(tilegame_home: Path, memory_store: MemoryStore):
    """No SOUL.md → loud failure (no silent fallback to a default identity)."""
    builder = PromptBuilder(agent_id="ghost", memory_store=memory_store)
    with pytest.raises(FileNotFoundError):
        builder.build({"type": "heartbeat"})


# --------------------------------------------------------------------------- #
# Standing goal + Strategy — universal proactivity contract + per-agent playstyle
# --------------------------------------------------------------------------- #


def test_standing_goal_appears_in_every_prompt(soul_md: Path, memory_store: MemoryStore):
    """Hardcoded universal — must be present regardless of memory / strategy /
    trigger state. This is the proactivity contract; agents cannot opt out."""
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "## Standing goal" in prompt
    # A phrase from the constant that should never change in v1.
    assert "wake without action is a wasted wake" in prompt
    # And the constant itself is exported for inspection.
    assert STANDING_GOAL.strip()[:40] in prompt


def test_strategy_section_rendered_when_strategy_md_present(
    soul_md: Path, strategy_md: Path, memory_store: MemoryStore
):
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "## Strategy" in prompt
    # Verbatim body from the fixture.
    assert "I play a balanced game" in prompt


def test_strategy_section_omitted_when_strategy_md_absent(
    soul_md: Path, memory_store: MemoryStore
):
    """No STRATEGY.md → no Strategy section. Standing goal still present
    (it's the universal floor)."""
    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build()
    assert "## Strategy" not in prompt
    assert "## Standing goal" in prompt


def test_section_order_includes_standing_goal_and_strategy(
    soul_md: Path, strategy_md: Path, memory_store: MemoryStore
):
    """Full ordering with all optional sections present."""
    memory_store.add("memory", "Owner prefers concise replies.")
    memory_store.load_from_disk()

    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build({"type": "heartbeat"})

    positions = {
        section: prompt.index(section)
        for section in (
            "## Identity",
            "## General guidelines",
            "## Standing goal",
            "## Strategy",
            "## Memory",
            "## Trigger context",
        )
    }
    assert (
        positions["## Identity"]
        < positions["## General guidelines"]
        < positions["## Standing goal"]
        < positions["## Strategy"]
        < positions["## Memory"]
        < positions["## Trigger context"]
    )


def test_strategy_loader_returns_none_when_missing(tilegame_home: Path):
    """STRATEGY.md is OPTIONAL — missing → None, not an exception."""
    loader = StrategyLoader("alex")
    assert loader.load() is None


def test_strategy_loader_reads_verbatim(strategy_md: Path):
    """No truncation, no injection scan, no normalization — same posture as SOUL.md."""
    raw = (FIXTURES_DIR / "STRATEGY.example.md").read_text(encoding="utf-8")
    loader = StrategyLoader("alex")
    assert loader.load() == raw


def test_strategy_loader_requires_agent_id():
    with pytest.raises(ValueError):
        StrategyLoader(agent_id="")


def test_strategy_loader_path_method(tilegame_home: Path):
    p = StrategyLoader("alex").path()
    assert p == tilegame_home / "agents" / "alex" / "STRATEGY.md"


# --------------------------------------------------------------------------- #
# LLMClient — construction + error classification + interface contract
# --------------------------------------------------------------------------- #


def _bare_config(monkeypatch) -> Config:
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    return Config.from_env()


def test_llm_client_initializes_without_api_call(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    assert client.config is cfg
    # No API client built yet — lazy.
    assert client._client is None


def test_llm_client_lazy_loads_openai_sdk_only_on_use(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    # Accessing the property builds (and caches) the underlying client.
    assert client._client is None
    obj = client.client
    assert obj is not None
    assert client._client is obj
    # Same instance returned on second access.
    assert client.client is obj


# --------------------------------------------------------------------------- #
# LLMClient — complete_streaming (Phase 2)
# --------------------------------------------------------------------------- #


class _FakeStream:
    """Minimal stand-in for openai.Stream. Implements __iter__ + __next__."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._idx = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _FakeCompletions:
    """Mimics ``client.chat.completions`` so we don't touch real HTTP."""

    def __init__(self, *, results=None, exceptions=None):
        # results: list of FakeStream to return on successive calls.
        # exceptions: list of exceptions to raise on successive calls
        #   (None entries fall through to results).
        self._results = list(results or [])
        self._exceptions = list(exceptions or [])
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._exceptions:
            exc = self._exceptions.pop(0)
            if exc is not None:
                raise exc
        if not self._results:
            raise AssertionError("FakeCompletions ran out of canned results")
        return self._results.pop(0)


class _FakeChat:
    def __init__(self, completions):
        self.completions = completions


class _FakeOpenAIClient:
    def __init__(self, completions):
        self.chat = _FakeChat(completions)


def _install_fake_openai(client: LLMClient, completions: _FakeCompletions) -> None:
    """Swap LLMClient's lazy proxy for a fake before any SDK import happens."""
    client._client = _FakeOpenAIClient(completions)


def test_llm_client_streaming_yields_chunks_from_sdk(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    chunks = ["chunk-a", "chunk-b", "chunk-c"]
    completions = _FakeCompletions(results=[_FakeStream(chunks)])
    _install_fake_openai(client, completions)

    received = list(
        client.complete_streaming(messages=[{"role": "user", "content": "hi"}])
    )
    assert received == chunks
    # stream=True was forced even though caller didn't pass it.
    assert completions.calls[0]["stream"] is True
    # temperature default from Config falls through.
    assert completions.calls[0]["temperature"] == pytest.approx(cfg.temperature)


def test_llm_client_streaming_forces_stream_true(clean_env, monkeypatch):
    """Caller passing stream=False is silently overridden — the whole point of
    complete_streaming is that the stream is on."""
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    completions = _FakeCompletions(results=[_FakeStream(["a"])])
    _install_fake_openai(client, completions)

    list(
        client.complete_streaming(
            messages=[{"role": "user", "content": "hi"}],
            stream=False,
        )
    )
    assert completions.calls[0]["stream"] is True


def test_llm_client_streaming_forwards_tools(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    completions = _FakeCompletions(results=[_FakeStream([])])
    _install_fake_openai(client, completions)

    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]
    list(
        client.complete_streaming(
            messages=[{"role": "user", "content": "hi"}],
            tools=tools,
        )
    )
    assert completions.calls[0]["tools"] == tools


def test_llm_client_streaming_model_override(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg)
    completions = _FakeCompletions(results=[_FakeStream([])])
    _install_fake_openai(client, completions)

    list(
        client.complete_streaming(
            messages=[{"role": "user", "content": "hi"}],
            model="custom-model",
        )
    )
    assert completions.calls[0]["model"] == "custom-model"


def test_llm_client_streaming_retries_before_first_delta(clean_env, monkeypatch):
    """Transient error opening the stream → retry once, then succeed."""
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg, max_retries=3, retry_base_delay=0.0, retry_max_delay=0.0)
    completions = _FakeCompletions(
        exceptions=[_FakeStatusError(503), None],
        results=[_FakeStream(["ok"])],
    )
    _install_fake_openai(client, completions)

    # Patch sleep to zero so tests are fast even if base_delay > 0.
    monkeypatch.setattr("harness.llm.client.time.sleep", lambda _s: None)

    received = list(
        client.complete_streaming(messages=[{"role": "user", "content": "hi"}])
    )
    assert received == ["ok"]
    # Two calls were made: the failed one then the retry.
    assert len(completions.calls) == 2


def test_llm_client_streaming_does_not_retry_auth(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg, max_retries=5, retry_base_delay=0.0, retry_max_delay=0.0)
    completions = _FakeCompletions(exceptions=[_FakeStatusError(401)])
    _install_fake_openai(client, completions)

    monkeypatch.setattr("harness.llm.client.time.sleep", lambda _s: None)

    with pytest.raises(_FakeStatusError):
        list(client.complete_streaming(messages=[{"role": "user", "content": "hi"}]))
    # Auth never retries; the second result/exception slot was never used.
    assert len(completions.calls) == 1


def test_llm_client_streaming_exhausts_retries(clean_env, monkeypatch):
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg, max_retries=2, retry_base_delay=0.0, retry_max_delay=0.0)
    completions = _FakeCompletions(
        exceptions=[_FakeStatusError(503), _FakeStatusError(503)],
    )
    _install_fake_openai(client, completions)

    monkeypatch.setattr("harness.llm.client.time.sleep", lambda _s: None)

    with pytest.raises(_FakeStatusError):
        list(client.complete_streaming(messages=[{"role": "user", "content": "hi"}]))
    # Both attempts consumed; final raises.
    assert len(completions.calls) == 2


class _ExplodingStream:
    """A stream that yields one chunk then raises mid-iteration."""

    def __init__(self):
        self._yielded = False

    def __iter__(self):
        return self

    def __next__(self):
        if not self._yielded:
            self._yielded = True
            return "first-chunk"
        raise _FakeStatusError(503)


def test_llm_client_streaming_does_not_retry_after_first_delta(clean_env, monkeypatch):
    """Once a chunk has been yielded, mid-stream errors propagate without retry.

    This mirrors Hermes' ``deltas_were_sent`` gate
    (chat_completion_helpers.py:1685) — retrying after partial delivery
    would duplicate text to the caller. Phase 2 of this harness ships only
    before-first-delta retries; mid-stream recovery is deferred.
    """
    cfg = _bare_config(monkeypatch)
    client = LLMClient(cfg, max_retries=3, retry_base_delay=0.0, retry_max_delay=0.0)
    completions = _FakeCompletions(results=[_ExplodingStream()])
    _install_fake_openai(client, completions)

    monkeypatch.setattr("harness.llm.client.time.sleep", lambda _s: None)

    chunks: list = []
    with pytest.raises(_FakeStatusError):
        for chunk in client.complete_streaming(
            messages=[{"role": "user", "content": "hi"}]
        ):
            chunks.append(chunk)
    # The first chunk was delivered before the explosion.
    assert chunks == ["first-chunk"]
    # No retry happened — only one stream was opened.
    assert len(completions.calls) == 1


class _FakeStatusError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"fake status {status_code}")
        self.status_code = status_code


@pytest.mark.parametrize(
    "status_code, expected",
    [
        (401, "auth"),
        (403, "auth"),
        (429, "rate_limit"),
        (500, "server_error"),
        (502, "server_error"),
        (503, "server_error"),
        (504, "server_error"),
        (529, "server_error"),
        (400, "other"),
        (404, "other"),
    ],
)
def test_classify_error_status_buckets(status_code: int, expected: str):
    assert classify_error(_FakeStatusError(status_code)) == expected


def test_classify_error_network_buckets():
    assert classify_error(TimeoutError()) == "network"
    assert classify_error(ConnectionError("reset")) == "network"


def test_classify_error_default_bucket():
    assert classify_error(ValueError("nope")) == "other"


def test_jittered_backoff_grows_with_attempt():
    # Same attempt N times: every result is within [delay, 1.5 * delay].
    delays = [jittered_backoff(1, base_delay=1.0, max_delay=30.0) for _ in range(10)]
    assert all(1.0 <= d <= 1.5 for d in delays)

    # Attempt 3 produces ~4s base (2^2).
    delays = [jittered_backoff(3, base_delay=1.0, max_delay=30.0) for _ in range(10)]
    assert all(4.0 <= d <= 6.0 for d in delays)


def test_jittered_backoff_caps_at_max():
    # A huge attempt is clamped at max_delay + jitter.
    delay = jittered_backoff(50, base_delay=1.0, max_delay=30.0)
    assert 30.0 <= delay <= 45.0


# --------------------------------------------------------------------------- #
# End-to-end sanity — the documented public surface works together.
# --------------------------------------------------------------------------- #


def test_end_to_end_phase_1_assembly(
    clean_env, monkeypatch, soul_md: Path, memory_store: MemoryStore
):
    """Config → MemoryStore → PromptBuilder → LLMClient, no real API call."""
    cfg = _bare_config(monkeypatch)
    memory_store.add("memory", "Owner prefers concise replies.")
    memory_store.load_from_disk()  # refresh snapshot

    builder = PromptBuilder(agent_id="alex", memory_store=memory_store)
    prompt = builder.build({"type": "heartbeat"})
    assert "## Identity" in prompt and "## Memory" in prompt and "## Trigger context" in prompt
    assert "Owner prefers concise replies." in prompt

    # Client builds cleanly without making any HTTP call.
    client = LLMClient(cfg)
    assert client.config.llm_model == "test-model"
