"""Layer 2 end-to-end: real game subprocess ↔ real auth ↔ live tokens.

Covers the integration surface that unit tests can't:

- Game server boots and protects all contract §6 endpoints with no extra wiring.
- The `npm run action-token mint` CLI produces a token that the running
  game accepts.
- Sending the same plaintext under the right Bearer header succeeds.
- Forged or wrong-agent tokens get the canonical ``403 {"error":"forbidden"}``
  response — byte-identical body across all rejection paths.

The fixture spins up a fresh game on a unique port + DATA_DIR so this test
doesn't collide with whatever may already be running on :3000, and tears
the subprocess down after the module finishes.

Run alongside the rest of the suite (``pytest -q``). Skipped automatically
when the game's ``node_modules`` isn't present (you haven't run
``npm install`` in ``game/server`` yet).
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

GAME_SERVER_DIR = Path("/Users/suedagul/hermes investigation/game/server")
NODE_MODULES = GAME_SERVER_DIR / "node_modules"

# How long to wait for `tsx watch` to start the Express server + run schema
# init. Local cold start is ~3-5s; 30s gives generous slack.
_BOOT_TIMEOUT_S = 30.0

# The canonical 403 body per LAYER2-CONTRACT.md §6.
_FORBIDDEN_BODY = {"error": "forbidden"}
_FORBIDDEN_BODY_TEXT = '{"error":"forbidden"}'


def _free_port() -> int:
    """Return an unused TCP port. Race-prone (the kernel may hand the same
    port to another process between our bind and the game's), but the
    window is small enough for a single-machine test that flakes only
    matter under heavy concurrent activity. Acceptable here."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(url: str, timeout: float) -> None:
    """Block until /api/health responds 2xx or raise after ``timeout`` seconds."""
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=1.0)
            if r.status_code < 400:
                return
        except httpx.HTTPError as e:
            last_err = e
        time.sleep(0.3)
    raise RuntimeError(
        f"game server at {url} did not become healthy within {timeout}s; "
        f"last error: {last_err!r}"
    )


@pytest.fixture(scope="module")
def game_server(tmp_path_factory):
    """Boot the game on a unique port + DATA_DIR; yield connection info; tear down.

    Module-scoped because boot is ~5s. All tests in this file share the
    same server instance but use unique agent_ids to stay isolated.
    """
    if not NODE_MODULES.exists():
        pytest.skip(
            f"game node_modules not installed at {NODE_MODULES}; "
            "run `npm install` in game/server first"
        )

    port = _free_port()
    data_dir = tmp_path_factory.mktemp("layer2_e2e_data")
    base_url = f"http://127.0.0.1:{port}"

    env = {
        **os.environ,
        "PORT": str(port),
        "DATA_DIR": str(data_dir),
        "NODE_ENV": "test",
    }

    proc = subprocess.Popen(
        ["npm", "run", "dev"],
        cwd=str(GAME_SERVER_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # New process group so SIGTERM hits the npm parent AND the tsx child.
        start_new_session=True,
    )
    try:
        _wait_for_health(f"{base_url}/api/health", timeout=_BOOT_TIMEOUT_S)
        yield {"url": base_url, "data_dir": data_dir, "port": port}
    finally:
        # `npm run dev` spawns tsx as a child; terminate the whole group.
        import signal

        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)


def _mint_token(agent_id: str, data_dir: Path) -> str:
    """Mint an action token via the game's CLI and return plaintext.

    The CLI prints the plaintext exactly once inside an ASCII banner; we
    pull it back out by regex. Match is anchored on the ``agt_<agent_id>_``
    prefix to be unambiguous even if the banner format changes.
    """
    env = {**os.environ, "DATA_DIR": str(data_dir)}
    result = subprocess.run(
        ["npm", "run", "--silent", "action-token", "--", "mint", agent_id],
        cwd=str(GAME_SERVER_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    pattern = re.compile(rf"(agt_{re.escape(agent_id)}_[A-Za-z0-9_\-]+)")
    match = pattern.search(result.stdout)
    if not match:
        raise RuntimeError(
            f"could not find token for {agent_id!r} in CLI output:\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    return match.group(1)


def _create_agent(base_url: str, agent_id: str, display_name: str) -> None:
    """Register the agent via /api/agent/join (unauthenticated in v1).

    Tolerates 409 (already registered) so tests are re-runnable against
    a leftover DB if the fixture is reused — but with module-scoped
    setup on a fresh tmp_path_factory, this should never hit 409.
    """
    r = httpx.post(
        f"{base_url}/api/agent/join",
        json={"agent_id": agent_id, "display_name": display_name},
        timeout=5.0,
    )
    if r.status_code == 409:
        return
    r.raise_for_status()


# ---------------------------------------------------------------------------
# Public endpoints stay reachable without auth (contract §11.1 #17)
# ---------------------------------------------------------------------------


def test_health_is_public(game_server):
    r = httpx.get(f"{game_server['url']}/api/health", timeout=2.0)
    assert r.status_code == 200
    assert r.json().get("status") == "ok"


def test_map_is_public(game_server):
    r = httpx.get(f"{game_server['url']}/api/map", timeout=2.0)
    assert r.status_code == 200


def test_skill_md_is_public(game_server):
    r = httpx.get(f"{game_server['url']}/skill.md", timeout=2.0)
    # /skill.md serves the published agent skill bundle; it must remain
    # reachable so games can publish their action surface to agents.
    assert r.status_code == 200
    assert r.text.strip() != ""


# ---------------------------------------------------------------------------
# Authenticated flow — the happy path
# ---------------------------------------------------------------------------


def test_authenticated_action_succeeds(game_server):
    """Mint a token, register the agent, fire a `wait` action with the
    Bearer header. The action is a no-op chosen so we don't depend on
    resource/tile state — but the route HITS the auth middleware first,
    so a 200 here proves auth passed."""
    _create_agent(game_server["url"], "auth_alex", "AuthAlex")
    token = _mint_token("auth_alex", game_server["data_dir"])
    r = httpx.post(
        f"{game_server['url']}/api/action/auth_alex/action",
        headers={"Authorization": f"Bearer {token}"},
        json={"action": {"type": "wait"}},
        timeout=5.0,
    )
    assert r.status_code == 200, (
        f"expected 200 with valid token, got {r.status_code}: {r.text}"
    )
    assert r.json().get("success") is True


def test_authenticated_world_read_succeeds(game_server):
    """GET /api/agent/:id/world is now protected (contract §6); a valid
    Bearer token gets through and returns the agent's world view."""
    _create_agent(game_server["url"], "world_alex", "WorldAlex")
    token = _mint_token("world_alex", game_server["data_dir"])
    r = httpx.get(
        f"{game_server['url']}/api/agent/world_alex/world",
        headers={"Authorization": f"Bearer {token}"},
        timeout=5.0,
    )
    assert r.status_code == 200
    body = r.json()
    assert "agent" in body
    assert body["agent"]["id"] == "world_alex"


# ---------------------------------------------------------------------------
# Rejection paths — same 403 body for every failure mode (contract §11.1 #14)
# ---------------------------------------------------------------------------


def test_no_token_returns_canonical_403(game_server):
    _create_agent(game_server["url"], "no_tok", "NoTok")
    r = httpx.post(
        f"{game_server['url']}/api/action/no_tok/action",
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_malformed_authorization_returns_canonical_403(game_server):
    _create_agent(game_server["url"], "malformed_alex", "MalformedAlex")
    r = httpx.post(
        f"{game_server['url']}/api/action/malformed_alex/action",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_random_token_returns_canonical_403(game_server):
    _create_agent(game_server["url"], "rand_alex", "RandAlex")
    r = httpx.post(
        f"{game_server['url']}/api/action/rand_alex/action",
        headers={
            "Authorization": "Bearer agt_rand_alex_completely_made_up_string_42",
        },
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_wrong_agent_token_rejected(game_server):
    """The URL's agent_id is authoritative (contract §5). A token minted
    for `cross_sam` presented at `cross_alex`'s endpoint must be rejected
    even though the token itself is cryptographically valid for sam."""
    _create_agent(game_server["url"], "cross_alex", "CrossAlex")
    _create_agent(game_server["url"], "cross_sam", "CrossSam")
    sam_token = _mint_token("cross_sam", game_server["data_dir"])
    r = httpx.post(
        f"{game_server['url']}/api/action/cross_alex/action",
        headers={"Authorization": f"Bearer {sam_token}"},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_nonexistent_agent_returns_canonical_403(game_server):
    """No enumeration oracle: a request to an agent that doesn't exist
    must return the same body as a wrong-token request (contract §11.1 #14)."""
    r = httpx.post(
        f"{game_server['url']}/api/action/ghost_agent_xyz/action",
        headers={"Authorization": "Bearer agt_ghost_agent_xyz_fake_token_here"},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_403_body_is_byte_identical_across_rejection_modes(game_server):
    """Every rejection path returns the exact same JSON body — no
    diagnostic differences that could leak which check failed."""
    _create_agent(game_server["url"], "byte_alex", "ByteAlex")
    # Mode 1: no header
    r1 = httpx.post(
        f"{game_server['url']}/api/action/byte_alex/action",
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    # Mode 2: malformed header
    r2 = httpx.post(
        f"{game_server['url']}/api/action/byte_alex/action",
        headers={"Authorization": "garbage"},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    # Mode 3: well-formed but wrong token
    r3 = httpx.post(
        f"{game_server['url']}/api/action/byte_alex/action",
        headers={"Authorization": "Bearer agt_byte_alex_x" * 4},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    # Mode 4: agent doesn't exist
    r4 = httpx.post(
        f"{game_server['url']}/api/action/nonexistent_xyz/action",
        headers={"Authorization": "Bearer agt_nonexistent_xyz_zz"},
        json={"action": {"type": "wait"}},
        timeout=2.0,
    )
    bodies = {r1.text, r2.text, r3.text, r4.text}
    assert len(bodies) == 1, (
        f"403 bodies should be byte-identical across rejection modes; "
        f"got {len(bodies)} distinct bodies: {bodies}"
    )
    assert bodies.pop() == _FORBIDDEN_BODY_TEXT


# ---------------------------------------------------------------------------
# Other contract §6 protected routes
# ---------------------------------------------------------------------------


def test_memory_endpoint_requires_auth(game_server):
    _create_agent(game_server["url"], "mem_alex", "MemAlex")
    r = httpx.post(
        f"{game_server['url']}/api/action/mem_alex/memory",
        json={"content": "test"},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_strategy_endpoint_requires_auth(game_server):
    _create_agent(game_server["url"], "strat_alex", "StratAlex")
    r = httpx.post(
        f"{game_server['url']}/api/action/strat_alex/strategy",
        json={"strategy": "play it cool"},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_messages_endpoint_requires_auth(game_server):
    """GET /api/agent/:id/messages was added to the protected list on
    2026-05-21 to close an intel-leak gap (contract §6)."""
    _create_agent(game_server["url"], "msg_alex", "MsgAlex")
    r = httpx.get(
        f"{game_server['url']}/api/agent/msg_alex/messages",
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY


def test_messages_read_endpoint_requires_auth(game_server):
    _create_agent(game_server["url"], "msgread_alex", "MsgreadAlex")
    r = httpx.post(
        f"{game_server['url']}/api/action/msgread_alex/messages/read",
        json={"message_ids": []},
        timeout=2.0,
    )
    assert r.status_code == 403
    assert r.json() == _FORBIDDEN_BODY
