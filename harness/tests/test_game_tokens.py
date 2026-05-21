"""Tests for the per-agent game-token store + CLI + http_call injection.

These exercise contract §11.2 (harness side, 10 tests minimum):

1.  ``GameTokenStore`` round-trip — add, list back.
2.  Atomic write — file is intact after a mid-write exception.
3.  ``chmod 600`` on the YAML on first write.
4.  ``fcntl`` lock under contention — both threads end up persisted.
5.  ``add_game_token.py`` rejects wrong-prefix tokens — exit non-zero.
6.  ``http_call`` to a URL matching the game origin attaches the Bearer.
7.  ``http_call`` to a non-game URL does NOT attach the header.
8.  Caller-supplied ``Authorization`` is overridden by harness injection.
9.  No token in store → tool error with the §9 message.
10. Multi-agent isolation — two separate ``register_http_tool`` calls
    yield handlers that each attach the right agent's token.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

import harness.tools.http_tool as http_tool_mod
from harness.config import Config
from harness.loop.game_tokens import GameToken, GameTokenStore
from harness.tools import dispatch, register_http_tool, registry


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def tilegame_home(tmp_path: Path, monkeypatch) -> Path:
    """Point TILEGAME_HOME at a fresh tmp dir for the duration of the test.

    Mirrors :func:`tests.test_context.tilegame_home`. Critical: this is
    how we guarantee tests NEVER touch the real ``~/.tilegame``.
    """
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def store(tmp_path: Path) -> GameTokenStore:
    """Construct a store at an explicit tmp path (no env reliance)."""
    return GameTokenStore(tmp_path / "game_tokens.yaml")


@pytest.fixture(autouse=True)
def _isolated_registry():
    """Snapshot/restore the global tool registry between tests."""
    snapshot = list(registry._tools.items())
    registry.clear()
    try:
        yield
    finally:
        registry.clear()
        for name, entry in snapshot:
            registry._tools[name] = entry


def _make_config(
    allowed: list[str] | None = None,
    game_base_url: str = "http://127.0.0.1:3000",
) -> Config:
    """Build a Config without touching .env (mirrors tests/test_http_tool.py)."""
    return Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-4o-mini",
        tilegame_home=Path("/tmp/test-tilegame"),
        allowed_hosts=allowed or [],
        game_base_url=game_base_url,
    )


def _install_transport(monkeypatch, transport: httpx.MockTransport) -> None:
    real_async_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", transport)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(http_tool_mod.httpx, "AsyncClient", _factory)


# --------------------------------------------------------------------------- #
# GameTokenStore core
# --------------------------------------------------------------------------- #


def test_empty_store_lists_nothing(store: GameTokenStore):
    assert store.list_all() == []
    assert store.list_for("alex") == []
    assert store.get_active("alex") is None


def test_add_round_trip(store: GameTokenStore):
    """Contract test 1: add a token, list it back."""
    entry = store.add("alex", "agt_alex_xyz", description="round-trip")
    assert entry.agent_id == "alex"
    assert entry.token == "agt_alex_xyz"
    assert entry.description == "round-trip"
    # Reload from disk in a fresh store — verifies persistence.
    fresh = GameTokenStore(store.path)
    persisted = fresh.list_for("alex")
    assert len(persisted) == 1
    assert persisted[0].token == "agt_alex_xyz"
    assert persisted[0].description == "round-trip"


def test_add_requires_agent_id_and_token(store: GameTokenStore):
    with pytest.raises(ValueError):
        store.add("", "agt_alex_xyz")
    with pytest.raises(ValueError):
        store.add("alex", "")


def test_get_active_returns_most_recent(store: GameTokenStore):
    """Add twice → newest token wins on get_active (older row stays for audit)."""
    store.add("alex", "agt_alex_first")
    store.add("alex", "agt_alex_second")
    active = store.get_active("alex")
    assert active is not None
    assert active.token == "agt_alex_second"
    # Both rows persist (we don't delete on add).
    assert len(store.list_for("alex")) == 2


def test_get_active_for_unknown_agent_returns_none(store: GameTokenStore):
    store.add("alex", "agt_alex_x")
    assert store.get_active("sam") is None
    assert store.get_active("") is None


def test_remove_drops_all_for_agent(store: GameTokenStore):
    store.add("alex", "agt_alex_x")
    store.add("alex", "agt_alex_y")
    store.add("sam", "agt_sam_z")
    dropped = store.remove("alex")
    assert dropped == 2
    assert store.get_active("alex") is None
    # Sam's untouched.
    assert store.get_active("sam") is not None


def test_remove_unknown_agent_is_noop(store: GameTokenStore):
    assert store.remove("nobody") == 0


def test_yaml_persistence_round_trip(tmp_path: Path):
    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_persist", description="rt")
    fresh = GameTokenStore(store.path)
    active = fresh.get_active("alex")
    assert active is not None
    assert active.token == "agt_alex_persist"
    assert active.description == "rt"


def test_constructor_defaults_to_tilegame_home(tilegame_home: Path):
    """No path arg → store lives at <TILEGAME_HOME>/game_tokens.yaml."""
    store = GameTokenStore()
    assert store.path == tilegame_home / "game_tokens.yaml"
    # File was created at construction time (so chmod 600 sticks).
    assert store.path.exists()


# --------------------------------------------------------------------------- #
# Contract test 2: atomic write doesn't leave the file half-written
# --------------------------------------------------------------------------- #


def test_atomic_write_intact_under_exception(tmp_path: Path, monkeypatch):
    """An exception mid-write must NOT leave a partial / corrupt file.

    Strategy: write a real entry, then force an exception inside
    ``yaml.safe_dump`` during a second ``add``. The temp file should be
    cleaned up and the original file's contents must match the
    pre-exception state byte-for-byte.
    """
    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_first", description="original")
    original_bytes = store.path.read_bytes()
    original_listdir = sorted(p.name for p in tmp_path.iterdir())

    # Monkeypatch yaml.safe_dump inside the game_tokens module to blow up.
    import harness.loop.game_tokens as gt_mod

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated disk-write failure")

    monkeypatch.setattr(gt_mod.yaml, "safe_dump", _boom)

    with pytest.raises(RuntimeError, match="simulated disk-write failure"):
        store.add("alex", "agt_alex_second")

    # Original file is byte-identical.
    assert store.path.read_bytes() == original_bytes
    # No stray temp file left behind.
    after_listdir = sorted(p.name for p in tmp_path.iterdir())
    # Only the lock file (created by _file_lock) may differ — and even
    # that exists in both snapshots after the first add.
    leftover = set(after_listdir) - set(original_listdir)
    assert not any(name.startswith(".game_tokens.") for name in leftover), (
        f"temp file leaked: leftover={leftover}"
    )


# --------------------------------------------------------------------------- #
# Contract test 3: chmod 600
# --------------------------------------------------------------------------- #


def test_file_is_chmod_600(tmp_path: Path):
    """First-write perms — plaintext at rest needs owner-only."""
    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_x")
    mode = os.stat(store.path).st_mode & 0o777
    # On macOS / Linux only — Windows doesn't support POSIX perms.
    if hasattr(os, "fchmod"):
        assert mode == 0o600


# --------------------------------------------------------------------------- #
# Contract test 4: fcntl lock under contention
# --------------------------------------------------------------------------- #


def test_concurrent_adds_both_persist(tmp_path: Path):
    """50 threads adding in parallel — every token must end up in the file.

    Same shape as test_webhook_tokens.test_concurrent_mints_atomic; the
    lock semantics are inherited verbatim from WebhookTokenStore so
    the test asserts the property at a similar load.
    """
    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    n = 50
    errors: list[BaseException] = []

    def worker(i: int):
        try:
            store.add("alex", f"agt_alex_thread{i}", description=f"t{i}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    fresh = GameTokenStore(store.path)
    assert len(fresh.list_for("alex")) == n


# --------------------------------------------------------------------------- #
# Contract test 5: add_game_token.py CLI rejects wrong-prefix tokens
# --------------------------------------------------------------------------- #


def _run_cli(argv: list[str], tilegame_home_dir: Path, expected_exit: int | None = None):
    """Invoke ``scripts/add_game_token.py`` in a subprocess (CLI smoke).

    We use subprocess instead of in-process ``main()`` so the test mirrors
    operator usage exactly (argparse, exit codes, stdout/stderr).
    """
    repo_root = Path(__file__).resolve().parent.parent
    cli_path = repo_root / "scripts" / "add_game_token.py"
    env = dict(os.environ)
    env["TILEGAME_HOME"] = str(tilegame_home_dir)
    result = subprocess.run(
        [sys.executable, str(cli_path), *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(repo_root),
    )
    if expected_exit is not None:
        assert result.returncode == expected_exit, (
            f"expected exit {expected_exit}, got {result.returncode}\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


def test_cli_rejects_wrong_agent_prefix(tilegame_home: Path):
    """Pasting `agt_sam_...` as `alex` must exit non-zero and NOT persist."""
    result = _run_cli(
        ["add", "alex", "agt_sam_thisIsSamsToken12345"],
        tilegame_home,
        expected_exit=1,
    )
    # Error message hints at the prefix mismatch.
    assert "agt_alex_" in result.stderr
    # And nothing was persisted.
    store = GameTokenStore(tilegame_home / "game_tokens.yaml")
    assert store.list_for("alex") == []


def test_cli_accepts_correct_prefix(tilegame_home: Path):
    """Happy path: `agt_alex_...` for `alex` persists."""
    result = _run_cli(
        ["add", "alex", "agt_alex_correctPrefixToken12345", "-d", "first add"],
        tilegame_home,
        expected_exit=0,
    )
    assert "added game token" in result.stdout
    store = GameTokenStore(tilegame_home / "game_tokens.yaml")
    tokens = store.list_for("alex")
    assert len(tokens) == 1
    assert tokens[0].token == "agt_alex_correctPrefixToken12345"
    assert tokens[0].description == "first add"


def test_cli_implicit_add_bare_positional(tilegame_home: Path):
    """`add_game_token.py alex <token>` (no subcommand) implies add."""
    result = _run_cli(
        ["alex", "agt_alex_implicitAdd456"],
        tilegame_home,
        expected_exit=0,
    )
    assert "added game token" in result.stdout
    store = GameTokenStore(tilegame_home / "game_tokens.yaml")
    assert len(store.list_for("alex")) == 1


def test_cli_list_after_add(tilegame_home: Path):
    # Use a long-enough token so the preview branch fires (>16 chars).
    full_token = "agt_alex_listMeBackPleaseAndThanks"
    _run_cli(
        ["add", "alex", full_token, "-d", "listed"],
        tilegame_home,
        expected_exit=0,
    )
    result = _run_cli(["list", "alex"], tilegame_home, expected_exit=0)
    # The CLI must never print the full plaintext — only a redacted preview.
    assert "agt_alex_lis" in result.stdout  # 12-char prefix appears
    assert full_token not in result.stdout  # full token redacted
    assert "listed" in result.stdout


def test_cli_remove_drops_tokens(tilegame_home: Path):
    _run_cli(
        ["add", "alex", "agt_alex_dropMe"],
        tilegame_home,
        expected_exit=0,
    )
    result = _run_cli(["remove", "alex"], tilegame_home, expected_exit=0)
    assert "removed 1" in result.stdout
    store = GameTokenStore(tilegame_home / "game_tokens.yaml")
    assert store.list_for("alex") == []


# --------------------------------------------------------------------------- #
# Contract test 6: http_call to game URL attaches Bearer header
# --------------------------------------------------------------------------- #


def test_game_url_attaches_bearer_header(tmp_path: Path, monkeypatch):
    """Outbound call to a URL matching ``Config.game_base_url`` gets auth."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_token123", description="test")

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    raw = dispatch(
        "http_call",
        {
            "url": "http://127.0.0.1:3000/api/agent/alex/action",
            "method": "POST",
            "body": {"direction": "north"},
        },
    )
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert seen["auth"] == "Bearer agt_alex_token123"


# --------------------------------------------------------------------------- #
# Contract test 7: non-game URL does NOT attach the header
# --------------------------------------------------------------------------- #


def test_non_game_url_does_not_attach_bearer(tmp_path: Path, monkeypatch):
    """An LLM-provider or messaging-gateway URL must NOT get the game token."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_secret123")

    config = _make_config(
        allowed=[r"^https://api\.openai\.com/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    raw = dispatch(
        "http_call",
        {"url": "https://api.openai.com/v1/whatever", "method": "GET"},
    )
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert seen["auth"] is None, (
        "non-game URL must NOT see the game token in headers"
    )


def test_url_similar_hostname_does_not_attach_bearer(tmp_path: Path, monkeypatch):
    """Substring-collision case: ``evil.com/?next=127.0.0.1:3000`` must NOT match."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_secret")

    config = _make_config(
        allowed=[r"^http://evil\.example\.com/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    raw = dispatch(
        "http_call",
        {"url": "http://evil.example.com/?next=http://127.0.0.1:3000/action"},
    )
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert seen["auth"] is None


# --------------------------------------------------------------------------- #
# Contract test 8: caller-supplied Authorization is overridden
# --------------------------------------------------------------------------- #


def test_caller_authorization_header_is_overridden(tmp_path: Path, monkeypatch):
    """If the LLM provides Authorization, the harness's injection wins."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_correct")

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    raw = dispatch(
        "http_call",
        {
            "url": "http://127.0.0.1:3000/api/agent/alex/action",
            "method": "POST",
            "body": {"x": 1},
            "headers": {"Authorization": "Bearer LLM_TRIED_TO_FORGE"},
        },
    )
    payload = json.loads(raw)
    assert payload["status"] == 200
    # Harness's token wins — LLM's forge attempt didn't reach the server.
    assert seen["auth"] == "Bearer agt_alex_correct"


def test_caller_authorization_lowercase_key_also_overridden(tmp_path: Path, monkeypatch):
    """LLM might emit ``authorization`` lowercased — still gets overridden."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_winner")

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    dispatch(
        "http_call",
        {
            "url": "http://127.0.0.1:3000/api/agent/alex/action",
            "method": "POST",
            "headers": {"authorization": "Bearer LLM_FORGED"},
        },
    )
    assert seen["auth"] == "Bearer agt_alex_winner"


# --------------------------------------------------------------------------- #
# Contract test 9: no game token → tool error with §9 message
# --------------------------------------------------------------------------- #


def test_no_token_in_store_returns_tool_error(tmp_path: Path, monkeypatch):
    """Outbound game call without a configured token MUST fail with a clear error.

    Per contract §9 last paragraph: never silently send unauthenticated.
    """
    called = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(200)

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    # Empty store — no token for alex.
    store = GameTokenStore(tmp_path / "game_tokens.yaml")

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex", game_token_store=store)

    raw = dispatch(
        "http_call",
        {"url": "http://127.0.0.1:3000/api/agent/alex/action", "method": "POST"},
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "no game token configured for agent alex" in payload["error"]
    assert "add_game_token.py" in payload["error"]
    assert "action-token mint" in payload["error"]
    # No HTTP request fired.
    assert called["count"] == 0


# --------------------------------------------------------------------------- #
# Contract test 10: multi-agent isolation
# --------------------------------------------------------------------------- #


def test_multi_agent_isolation(tmp_path: Path, monkeypatch):
    """Two register_http_tool calls (alex, sam) yield two closures.

    Because the registry has one ``http_call`` slot per process, only the
    latest registered handler is *callable* at any moment — but the
    closure-per-call pattern means each ``register_http_tool`` builds a
    handler that closes over a specific agent_id. We dispatch right after
    each registration to verify each binding attaches the correct token.
    """
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    store = GameTokenStore(tmp_path / "game_tokens.yaml")
    store.add("alex", "agt_alex_AAA")
    store.add("sam", "agt_sam_SSS")

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )

    # Register as alex, dispatch → alex's token attached.
    register_http_tool(config, agent_id="alex", game_token_store=store)
    dispatch(
        "http_call",
        {"url": "http://127.0.0.1:3000/api/agent/alex/action", "method": "POST"},
    )

    # Re-register as sam (replacing the binding in the registry) and
    # dispatch — sam's token attaches, alex's doesn't leak.
    register_http_tool(config, agent_id="sam", game_token_store=store)
    dispatch(
        "http_call",
        {"url": "http://127.0.0.1:3000/api/agent/sam/action", "method": "POST"},
    )

    assert seen == ["Bearer agt_alex_AAA", "Bearer agt_sam_SSS"]


# --------------------------------------------------------------------------- #
# Additional: backwards-compat (one-arg) shape still works
# --------------------------------------------------------------------------- #


def test_register_http_tool_one_arg_form_still_works(monkeypatch):
    """``register_http_tool(config)`` keeps working — defaults disable injection.

    Verifies the existing-tests-don't-break property of the signature change.
    """
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    # One-arg form — same as every existing test_http_tool.py call.
    register_http_tool(config)

    # Without agent_id + game_token_store, even game URLs don't get auth.
    raw = dispatch(
        "http_call",
        {"url": "http://127.0.0.1:3000/api/agent/alex/action", "method": "POST"},
    )
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert seen["auth"] is None


def test_register_http_tool_partial_args_disables_injection(monkeypatch):
    """Only one of (agent_id, store) → no injection (defensive).

    The contract says both must be set to enable injection. Passing one
    but not the other shouldn't suddenly attach auth from a missing
    store, nor (when the store is set but agent_id isn't) attach from
    nowhere.
    """
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))

    config = _make_config(
        allowed=[r"^http://127\.0\.0\.1:3000/"],
        game_base_url="http://127.0.0.1:3000",
    )
    register_http_tool(config, agent_id="alex")  # no store
    dispatch(
        "http_call",
        {"url": "http://127.0.0.1:3000/api/agent/alex/action", "method": "POST"},
    )
    assert seen.get("auth") is None


# --------------------------------------------------------------------------- #
# URL match helper unit test
# --------------------------------------------------------------------------- #


def test_url_matches_game_origin_exact():
    f = http_tool_mod._url_matches_game_origin
    assert f("http://127.0.0.1:3000/x", "http://127.0.0.1:3000") is True
    assert f("http://127.0.0.1:3000/api/agent/alex", "http://127.0.0.1:3000") is True


def test_url_matches_game_origin_rejects_substring_collision():
    f = http_tool_mod._url_matches_game_origin
    # The game URL appears as a query-param substring but origin differs.
    assert f("http://evil.example.com/?x=http://127.0.0.1:3000", "http://127.0.0.1:3000") is False
    # Different port.
    assert f("http://127.0.0.1:4000/x", "http://127.0.0.1:3000") is False
    # Different scheme.
    assert f("https://127.0.0.1:3000/x", "http://127.0.0.1:3000") is False
    # Different host.
    assert f("http://localhost:3000/x", "http://127.0.0.1:3000") is False


def test_url_matches_game_origin_empty_inputs():
    f = http_tool_mod._url_matches_game_origin
    assert f("", "http://127.0.0.1:3000") is False
    assert f("http://127.0.0.1:3000/x", "") is False
    assert f("not-a-url", "http://127.0.0.1:3000") is False


# --------------------------------------------------------------------------- #
# GameToken dataclass is frozen
# --------------------------------------------------------------------------- #


def test_gametoken_is_frozen():
    import dataclasses

    t = GameToken(agent_id="alex", token="agt_alex_x", added_at="2026-05-21T00:00:00Z")
    with pytest.raises(dataclasses.FrozenInstanceError):
        t.token = "different"  # type: ignore[misc]
