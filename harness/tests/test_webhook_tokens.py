"""Tests for the per-agent webhook token store + WebhookListener integration."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from harness.loop.webhook import WebhookListener
from harness.loop.webhook_tokens import (
    WebhookToken,
    WebhookTokenStore,
    _hash_token,
)


# --------------------------------------------------------------------------- #
# WebhookTokenStore — core API
# --------------------------------------------------------------------------- #


@pytest.fixture
def store(tmp_path: Path) -> WebhookTokenStore:
    return WebhookTokenStore(tmp_path / "webhook_tokens.yaml")


def test_empty_store_lists_no_tokens(store):
    assert store.list_all() == []
    assert store.list_active() == []
    assert store.list_active("alex") == []


def test_mint_returns_plaintext_and_persists_hash(store):
    plaintext, entry = store.mint("alex", description="test")
    # Plaintext has the attribution prefix.
    assert plaintext.startswith("wht_alex_")
    # Hash is sha256: prefixed.
    assert entry.token_hash.startswith("sha256:")
    # token_id is 8 chars (the random suffix's first 8).
    assert len(entry.token_id) == 8
    # Persistence — a fresh store reads the same row.
    fresh = WebhookTokenStore(store.path)
    assert len(fresh.list_active("alex")) == 1


def test_mint_with_description_persists_it(store):
    _, entry = store.mint("alex", description="game.example.com")
    assert entry.description == "game.example.com"


def test_mint_without_agent_id_raises(store):
    with pytest.raises(ValueError):
        store.mint("")


def test_verify_accepts_minted_token(store):
    plaintext, _ = store.mint("alex")
    assert store.verify("alex", plaintext) is True


def test_verify_rejects_wrong_token(store):
    store.mint("alex")
    assert store.verify("alex", "wht_alex_wrong") is False


def test_verify_rejects_token_from_other_agent(store):
    plaintext_alex, _ = store.mint("alex")
    store.mint("sam")
    # Alex's token must NOT verify against Sam.
    assert store.verify("sam", plaintext_alex) is False


def test_verify_rejects_empty_inputs(store):
    plaintext, _ = store.mint("alex")
    assert store.verify("", plaintext) is False
    assert store.verify("alex", "") is False


def test_revoke_marks_token_inactive(store):
    plaintext, entry = store.mint("alex")
    assert store.revoke("alex", entry.token_id) is True
    # Now verify fails.
    assert store.verify("alex", plaintext) is False
    # The entry stays in list_all (audit), just with revoked=True.
    all_tokens = store.list_all()
    assert len(all_tokens) == 1
    assert all_tokens[0].revoked is True
    assert all_tokens[0].revoked_at is not None


def test_revoke_unknown_token_returns_false(store):
    assert store.revoke("alex", "nonexistent") is False


def test_revoke_only_matches_correct_agent(store):
    _, entry_alex = store.mint("alex")
    # Revoking with Sam's agent_id must NOT touch Alex's token.
    assert store.revoke("sam", entry_alex.token_id) is False
    assert len(store.list_active("alex")) == 1


def test_revoke_already_revoked_returns_false(store):
    _, entry = store.mint("alex")
    assert store.revoke("alex", entry.token_id) is True
    # Second call finds no active match.
    assert store.revoke("alex", entry.token_id) is False


def test_list_active_filters_by_agent(store):
    store.mint("alex")
    store.mint("alex")
    store.mint("sam")
    assert len(store.list_active("alex")) == 2
    assert len(store.list_active("sam")) == 1


def test_list_active_excludes_revoked(store):
    _, entry = store.mint("alex")
    store.mint("alex")  # second token
    store.revoke("alex", entry.token_id)
    assert len(store.list_active("alex")) == 1


def test_concurrent_mints_atomic(tmp_path):
    """50 threads minting in parallel — all 50 must end up persisted, no clobber."""
    store = WebhookTokenStore(tmp_path / "webhook_tokens.yaml")
    n = 50
    errors: list[BaseException] = []

    def worker():
        try:
            store.mint("alex", description=f"thread-{threading.get_ident()}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    fresh = WebhookTokenStore(store.path)
    assert len(fresh.list_active("alex")) == n


def test_yaml_persistence_round_trip(tmp_path):
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, entry = store.mint("alex", description="round-trip")
    fresh = WebhookTokenStore(store.path)
    active = fresh.list_active("alex")
    assert len(active) == 1
    assert active[0].agent_id == entry.agent_id
    assert active[0].token_id == entry.token_id
    assert active[0].description == "round-trip"
    # Verify still works on the freshly-loaded store.
    assert fresh.verify("alex", plaintext) is True


def test_hash_function_deterministic():
    assert _hash_token("abc") == _hash_token("abc")
    assert _hash_token("abc") != _hash_token("abd")


def test_file_is_chmod_600(tmp_path):
    import os

    store = WebhookTokenStore(tmp_path / "wt.yaml")
    store.mint("alex")
    mode = os.stat(store.path).st_mode & 0o777
    # On macOS / Linux, chmod 600. Skip the assertion on platforms where
    # POSIX perms don't apply (Windows).
    if hasattr(os, "fchmod"):
        assert mode == 0o600


# --------------------------------------------------------------------------- #
# WebhookListener integration with the token store
# --------------------------------------------------------------------------- #


async def _async_handler_capture():
    received: list = []

    async def handler(trigger):
        received.append(trigger)
        return {"ok": True}

    return handler, received


async def test_webhook_listener_accepts_per_agent_token(tmp_path):
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, _ = store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/hooks/game/alex",
            json={"event": "tile_eaten"},
            headers={"X-Tilegame-Token": plaintext},
        )
        assert resp.status == 202

    assert len(received) == 1
    assert received[0].agent_id == "alex"


async def test_webhook_listener_rejects_token_for_other_agent(tmp_path):
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext_alex, _ = store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        # Try to use Alex's token to wake Sam — must 403.
        resp = await client.post(
            "/hooks/game/sam",
            json={},
            headers={"X-Tilegame-Token": plaintext_alex},
        )
        assert resp.status == 403

    assert received == []


async def test_webhook_listener_falls_back_to_shared_token(tmp_path):
    """When store has no per-agent token but shared token is set, shared works."""
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    # No mint — store is empty.
    listener = WebhookListener(handler, token="legacy-token", token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/hooks/game/alex",
            json={},
            headers={"X-Tilegame-Token": "legacy-token"},
        )
        assert resp.status == 202

    assert len(received) == 1


async def test_webhook_listener_revoked_token_rejected(tmp_path):
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, entry = store.mint("alex")
    store.revoke("alex", entry.token_id)

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/hooks/game/alex",
            json={},
            headers={"X-Tilegame-Token": plaintext},
        )
        assert resp.status == 403

    assert received == []


async def test_webhook_listener_no_token_no_store_rejects_all(tmp_path):
    handler, received = await _async_handler_capture()
    # No shared token, no store — pure fail-closed.
    listener = WebhookListener(handler, token=None, token_store=None)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/hooks/game/alex",
            json={},
            headers={"X-Tilegame-Token": "anything"},
        )
        assert resp.status == 403

    assert received == []


# --------------------------------------------------------------------------- #
# CLAWQUEST / OpenClaw-spec game webhook endpoint
# --------------------------------------------------------------------------- #


async def test_clawquest_endpoint_accepts_bearer_auth(tmp_path):
    """Game POSTs to /agents/<id>/hooks/agent with Authorization: Bearer."""
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, _ = store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/agents/alex/hooks/agent",
            json={
                "message": "Your western tile is under attack",
                "name": "CLAWQUEST",
                "sessionKey": "abc123",
                "wakeMode": "now",
            },
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert resp.status == 202

    assert len(received) == 1
    trigger = received[0]
    assert trigger.agent_id == "alex"
    assert trigger.type.value == "game_webhook"
    # Game payload passed through verbatim
    assert trigger.payload["message"] == "Your western tile is under attack"
    assert trigger.payload["sessionKey"] == "abc123"
    assert trigger.payload["wakeMode"] == "now"


async def test_clawquest_endpoint_rejects_invalid_bearer(tmp_path):
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/agents/alex/hooks/agent",
            json={"message": "anything"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert resp.status == 403

    assert received == []


async def test_clawquest_endpoint_rejects_missing_auth(tmp_path):
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        # No Authorization header at all.
        resp = await client.post(
            "/agents/alex/hooks/agent",
            json={"message": "anything"},
        )
        assert resp.status == 403

    assert received == []


async def test_clawquest_endpoint_rejects_cross_agent_token(tmp_path):
    """Alex's token can't wake Sam."""
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    alex_plaintext, _ = store.mint("alex")
    store.mint("sam")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/agents/sam/hooks/agent",
            json={"message": "anything"},
            headers={"Authorization": f"Bearer {alex_plaintext}"},
        )
        assert resp.status == 403

    assert received == []


async def test_clawquest_endpoint_accepts_x_tilegame_header_too(tmp_path):
    """The new endpoint accepts both auth styles — Bearer (game default) and X-Tilegame-Token (legacy)."""
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, _ = store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/agents/alex/hooks/agent",
            json={"message": "test"},
            headers={"X-Tilegame-Token": plaintext},
        )
        assert resp.status == 202

    assert len(received) == 1


async def test_hooks_game_endpoint_also_accepts_bearer(tmp_path):
    """The legacy /hooks/game/<id> endpoint also accepts Bearer auth now."""
    handler, received = await _async_handler_capture()
    store = WebhookTokenStore(tmp_path / "wt.yaml")
    plaintext, _ = store.mint("alex")

    listener = WebhookListener(handler, token=None, token_store=store)
    app = listener._build_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/hooks/game/alex",
            json={"event": "tile_eaten"},
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert resp.status == 202

    assert len(received) == 1
