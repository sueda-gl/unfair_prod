"""Tests for the WhatsApp subsystem.

Coverage:
  * ``WhatsAppAccountPool`` — add/mark_paired/assign/release/lookup,
    atomic concurrent writes, malformed input tolerance.
  * ``WhatsAppAdapter`` against a mocked bridge HTTP server (aiohttp
    test_utils): connect health probe, send JSON shape, long-poll →
    MessageEvent, bound_agent_id mode skips resolve_agent, DM
    allowlist enforcement, group messages silently dropped.
  * ``WhatsAppBridgeManager`` — graceful skip when node missing;
    accounts-config tmp JSON is written correctly; start() doesn't
    crash without node_modules (returns False).
  * ``pair_whatsapp.py`` smoke — dry-run with mocked subprocess.run
    and node-version check; verify pool state after success/failure.
  * Bridge JS syntax via ``node --check``.

Real WhatsApp / Baileys is never touched.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web

from harness.gateway.config import Platform
from harness.gateway.platforms.base import MessageEvent
from harness.gateway.platforms.whatsapp import (
    DEFAULT_REPLY_PREFIX,
    WhatsAppAccountConfig,
    WhatsAppAdapter,
    WhatsAppBridgeManager,
)
from harness.gateway.whatsapp_pool import WhatsAppAccount, WhatsAppAccountPool


# --------------------------------------------------------------------------- #
# WhatsAppAccountPool tests
# --------------------------------------------------------------------------- #


@pytest.fixture
def pool_path(tmp_path: Path) -> Path:
    return tmp_path / "whatsapp.yaml"


def test_pool_constructor_creates_empty_file(pool_path):
    assert not pool_path.exists()
    pool = WhatsAppAccountPool(path=pool_path)
    assert pool_path.exists()
    assert pool.list_entries() == []


def test_pool_default_path_under_tilegame_home(monkeypatch, tmp_path):
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool = WhatsAppAccountPool()
    expected = tmp_path / "bot_pool" / "whatsapp.yaml"
    assert pool.path == expected
    assert expected.exists()


def test_add_account_creates_entry(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    sd = tmp_path / "sessions" / "alex"
    entry = pool.add_account("alex", session_dir=sd)
    assert entry.account_id == "alex"
    assert entry.session_dir == str(sd.expanduser().resolve())
    assert entry.paired is False
    assert entry.paired_at is None
    assert entry.assigned_to is None
    # Round-trip survives.
    fresh = WhatsAppAccountPool(path=pool_path)
    assert fresh.list_entries() == [entry]


def test_add_account_idempotent(pool_path, tmp_path):
    """Adding the same account_id twice returns the existing entry."""
    pool = WhatsAppAccountPool(path=pool_path)
    a = pool.add_account("alex", session_dir=tmp_path / "a")
    b = pool.add_account("alex", session_dir=tmp_path / "b")  # different dir
    assert a == b
    # Only one row.
    assert len(pool.list_entries()) == 1


def test_add_account_rejects_empty_id(pool_path):
    pool = WhatsAppAccountPool(path=pool_path)
    with pytest.raises(ValueError):
        pool.add_account("")


def test_add_account_derives_default_session_dir(pool_path, monkeypatch, tmp_path):
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool = WhatsAppAccountPool(path=pool_path)
    entry = pool.add_account("alex")  # no session_dir
    expected = str((tmp_path / "whatsapp" / "sessions" / "alex").resolve())
    assert entry.session_dir == expected


def test_mark_paired_flips_flag_with_timestamp(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    pool.add_account("alex", session_dir=tmp_path / "a")
    assert pool.mark_paired("alex") is True
    entry = pool.lookup("alex")
    assert entry.paired is True
    assert entry.paired_at is not None
    # ISO-8601 with timezone offset.
    assert "T" in entry.paired_at
    assert "+" in entry.paired_at or "Z" in entry.paired_at


def test_mark_paired_unknown_returns_false(pool_path):
    pool = WhatsAppAccountPool(path=pool_path)
    assert pool.mark_paired("ghost") is False


def test_mark_paired_idempotent_preserves_original_timestamp(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    pool.add_account("alex", session_dir=tmp_path / "a")
    pool.mark_paired("alex")
    ts1 = pool.lookup("alex").paired_at
    # Re-mark — timestamp must NOT change (audit trail of original pairing).
    pool.mark_paired("alex")
    ts2 = pool.lookup("alex").paired_at
    assert ts1 == ts2


def test_assign_and_release(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    pool.add_account("alex", session_dir=tmp_path / "a")
    assert pool.assign("alex", "agent-alex") is True
    assert pool.lookup_for_agent("agent-alex").account_id == "alex"
    assert pool.release("agent-alex") is True
    assert pool.lookup_for_agent("agent-alex") is None
    # Re-release is a no-op.
    assert pool.release("agent-alex") is False


def test_assign_unknown_account_returns_false(pool_path):
    pool = WhatsAppAccountPool(path=pool_path)
    assert pool.assign("ghost", "agent-x") is False


def test_assign_rejects_empty_agent_id(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    pool.add_account("alex", session_dir=tmp_path / "a")
    with pytest.raises(ValueError):
        pool.assign("alex", "")


def test_list_paired_and_pending_pair(pool_path, tmp_path):
    pool = WhatsAppAccountPool(path=pool_path)
    pool.add_account("alex", session_dir=tmp_path / "a")
    pool.add_account("sam", session_dir=tmp_path / "s")
    pool.mark_paired("alex")
    paired = pool.list_paired()
    pending = pool.list_pending_pair()
    assert len(paired) == 1 and paired[0].account_id == "alex"
    assert len(pending) == 1 and pending[0].account_id == "sam"


def test_pool_atomic_under_concurrent_writes(pool_path, tmp_path):
    """10 threads simultaneously add accounts + mark-paired — no torn yaml."""
    pool = WhatsAppAccountPool(path=pool_path)

    def worker(idx: int) -> None:
        pool.add_account(f"agent-{idx:02d}", session_dir=tmp_path / f"sess-{idx:02d}")
        pool.mark_paired(f"agent-{idx:02d}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # File parses cleanly and every entry exists and is paired.
    final = WhatsAppAccountPool(path=pool_path)
    entries = final.list_entries()
    assert len(entries) == 10
    assert all(e.paired for e in entries)
    assert len({e.account_id for e in entries}) == 10


def test_pool_malformed_yaml_returns_empty(pool_path):
    pool_path.write_text("not: valid: yaml: [\n", encoding="utf-8")
    pool = WhatsAppAccountPool(path=pool_path)
    assert pool.list_entries() == []


def test_pool_skips_malformed_rows(pool_path):
    pool_path.write_text(
        "\n".join(
            [
                "accounts:",
                "  - account_id: ok",
                "    session_dir: /tmp/ok",
                "  - account_id: ''",
                "    session_dir: /tmp/no_id",
                "  - account_id: no_dir",
                "    session_dir: ''",
                "  - 'string row'",
                "  - account_id: ok2",
                "    session_dir: /tmp/ok2",
                "",
            ]
        ),
        encoding="utf-8",
    )
    pool = WhatsAppAccountPool(path=pool_path)
    ids = [e.account_id for e in pool.list_entries()]
    assert ids == ["ok", "ok2"]


# --------------------------------------------------------------------------- #
# WhatsAppAdapter against a mock bridge
# --------------------------------------------------------------------------- #


class _MockBridge:
    """Aiohttp-backed mock of the Node bridge.

    Records every send call (``self.sends``) and lets tests script the
    ``/health`` response + the ``/messages`` queue.
    """

    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_get("/health", self._health)
        self.app.router.add_get(
            "/accounts/{account_id}/messages", self._messages
        )
        self.app.router.add_post(
            "/accounts/{account_id}/send", self._send
        )
        self.app.router.add_post(
            "/accounts/{account_id}/typing", self._typing
        )
        self.app.router.add_get(
            "/accounts/{account_id}/chat/{chat_id}", self._chat
        )
        # Scriptable state.
        self.health_payload: dict[str, Any] = {
            "bridge": "ok",
            "accounts": {"alex": {"status": "connected", "queueLength": 0}},
        }
        self.messages_per_account: dict[str, list[dict]] = {}
        self.sends: list[dict] = []
        self.typings: list[dict] = []

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(self.health_payload)

    async def _messages(self, request: web.Request) -> web.Response:
        account_id = request.match_info["account_id"]
        msgs = self.messages_per_account.pop(account_id, [])
        return web.json_response(msgs)

    async def _send(self, request: web.Request) -> web.Response:
        account_id = request.match_info["account_id"]
        body = await request.json()
        self.sends.append({"account_id": account_id, "body": body})
        return web.json_response({
            "success": True,
            "messageId": f"sent-{len(self.sends):03d}",
            "messageIds": [f"sent-{len(self.sends):03d}"],
        })

    async def _typing(self, request: web.Request) -> web.Response:
        account_id = request.match_info["account_id"]
        body = await request.json()
        self.typings.append({"account_id": account_id, "body": body})
        return web.json_response({"success": True})

    async def _chat(self, request: web.Request) -> web.Response:
        return web.json_response({
            "name": request.match_info["chat_id"].split("@", 1)[0],
            "isGroup": False,
            "participants": [],
        })


@pytest.fixture
async def mock_bridge():
    """Spin up a real aiohttp.web server bound to 127.0.0.1:<random-port>.

    Avoids the pytest-aiohttp dep — we manually run the AppRunner + TCPSite.
    Cleanly torn down via finally.
    """
    bridge = _MockBridge()
    runner = web.AppRunner(bridge.app)
    await runner.setup()
    # Bind to port 0 = let the OS pick a free port.
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    # Reach into the runner to find the actual bound port.
    port = runner.addresses[0][1]
    bridge.url = f"http://127.0.0.1:{port}"
    try:
        yield bridge
    finally:
        await runner.cleanup()


async def test_adapter_connect_probes_health(mock_bridge):
    """connect() succeeds when /health reports our account 'connected'."""
    mock_bridge.health_payload = {
        "bridge": "ok",
        "accounts": {"alex": {"status": "connected", "queueLength": 0}},
    }
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    ok = await adapter.connect()
    assert ok is True
    assert adapter.is_connected
    await adapter.disconnect()
    assert not adapter.is_connected


async def test_adapter_connect_fails_when_account_not_connected(mock_bridge):
    mock_bridge.health_payload = {
        "bridge": "ok",
        "accounts": {"alex": {"status": "needs_pairing", "queueLength": 0}},
    }
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    ok = await adapter.connect()
    assert ok is False
    assert not adapter.is_connected


async def test_adapter_connect_fails_when_account_absent(mock_bridge):
    """If our account_id isn't in the bridge's roster, connect returns False."""
    mock_bridge.health_payload = {"bridge": "ok", "accounts": {}}
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    ok = await adapter.connect()
    assert ok is False


async def test_adapter_send_builds_correct_json(mock_bridge):
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    await adapter.connect()
    result = await adapter.send(
        chat_id="1234567890@s.whatsapp.net",
        content="hi there",
    )
    assert result.success is True
    assert result.message_id == "sent-001"
    assert mock_bridge.sends[0]["account_id"] == "alex"
    body = mock_bridge.sends[0]["body"]
    assert body["chatId"] == "1234567890@s.whatsapp.net"
    assert body["message"] == "hi there"
    assert "replyTo" not in body  # we didn't pass one
    await adapter.disconnect()


async def test_adapter_send_with_reply_to(mock_bridge):
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    await adapter.connect()
    await adapter.send(
        chat_id="1234567890@s.whatsapp.net",
        content="hi",
        reply_to="msg-id-xyz",
    )
    body = mock_bridge.sends[0]["body"]
    assert body["replyTo"] == "msg-id-xyz"
    await adapter.disconnect()


async def test_adapter_send_when_not_connected(mock_bridge):
    """send() before connect() returns success=False."""
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    result = await adapter.send(chat_id="x", content="y")
    assert result.success is False
    assert "Not connected" in (result.error or "")


async def test_adapter_long_poll_builds_message_event(mock_bridge):
    """Inbound /messages → MessageEvent via the registered handler."""
    mock_bridge.messages_per_account["alex"] = [
        {
            "messageId": "wamid.123",
            "chatId": "1234567890@s.whatsapp.net",
            "senderId": "1234567890@s.whatsapp.net",
            "senderName": "Sue",
            "chatName": "Sue",
            "isGroup": False,
            "body": "hello agent",
            "hasMedia": False,
            "mediaType": "",
            "botIds": [],
            "timestamp": 1714560000,
        }
    ]
    received: list[MessageEvent] = []

    async def handler(event: MessageEvent) -> None:
        received.append(event)

    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    adapter.set_message_handler(handler)
    await adapter.connect()
    # Wait for the poll loop to pick up the message.
    await asyncio.wait_for(_wait_for(lambda: len(received) >= 1), timeout=5)
    await adapter.disconnect()

    assert len(received) == 1
    ev = received[0]
    assert ev.text == "hello agent"
    assert ev.source.agent_id == "alex"
    assert ev.source.platform == Platform.WHATSAPP
    assert ev.source.chat_type == "dm"
    assert ev.source.user_id == "1234567890@s.whatsapp.net"
    assert ev.message_id == "wamid.123"


async def test_adapter_dm_allowlist_drops_non_allowlisted(mock_bridge):
    """A stranger DM is dropped without firing the handler."""
    mock_bridge.messages_per_account["alex"] = [
        {
            "messageId": "wamid.bad",
            "chatId": "9999@s.whatsapp.net",
            "senderId": "9999@s.whatsapp.net",
            "senderName": "Stranger",
            "isGroup": False,
            "body": "are you there",
            "hasMedia": False,
            "mediaType": "",
            "botIds": [],
            "timestamp": 1,
        }
    ]
    received: list[MessageEvent] = []

    async def handler(event: MessageEvent) -> None:
        received.append(event)

    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],  # only this sender is allowed
    )
    adapter.set_message_handler(handler)
    await adapter.connect()
    # Give the poll loop time to fire and drop the message.
    await asyncio.sleep(1.5)
    await adapter.disconnect()
    assert received == []


async def test_adapter_group_message_silently_dropped(mock_bridge):
    """Group messages (chatId ends in @g.us) are dropped — DMs only in v1."""
    mock_bridge.messages_per_account["alex"] = [
        {
            "messageId": "wamid.grp",
            "chatId": "12345-67890@g.us",
            "senderId": "1234567890@s.whatsapp.net",  # allowlisted sender
            "senderName": "Sue",
            "isGroup": True,
            "body": "group ping",
            "hasMedia": False,
            "mediaType": "",
            "botIds": [],
            "timestamp": 1,
        }
    ]
    received: list[MessageEvent] = []

    async def handler(event: MessageEvent) -> None:
        received.append(event)

    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    adapter.set_message_handler(handler)
    await adapter.connect()
    await asyncio.sleep(1.5)
    await adapter.disconnect()
    assert received == []


async def test_adapter_bound_mode_skips_resolve_agent(mock_bridge):
    """In bound mode, the inbound event has bound_agent_id; resolve_agent unused."""
    mock_bridge.messages_per_account["alex"] = [
        {
            "messageId": "wamid.1",
            "chatId": "1234567890@s.whatsapp.net",
            "senderId": "1234567890@s.whatsapp.net",
            "senderName": "Sue",
            "isGroup": False,
            "body": "hi",
            "hasMedia": False,
            "mediaType": "",
            "botIds": [],
            "timestamp": 1,
        }
    ]
    received: list[MessageEvent] = []
    resolve_calls: list[str] = []

    async def handler(event: MessageEvent) -> None:
        received.append(event)

    def resolve_agent(user_id: str) -> str | None:
        resolve_calls.append(user_id)
        return "WRONG_AGENT"

    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",  # bound mode
        allowed_owners=["1234567890"],
    )
    adapter.resolve_agent = resolve_agent
    adapter.set_message_handler(handler)
    await adapter.connect()
    await asyncio.wait_for(_wait_for(lambda: len(received) >= 1), timeout=5)
    await adapter.disconnect()

    assert received[0].source.agent_id == "alex"  # bound id wins
    assert resolve_calls == []  # resolver never called in bound mode


async def test_adapter_typing_indicator_best_effort(mock_bridge):
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url=mock_bridge.url,
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    await adapter.connect()
    await adapter.send_typing("1234567890@s.whatsapp.net")
    assert len(mock_bridge.typings) == 1
    assert mock_bridge.typings[0]["body"]["chatId"] == "1234567890@s.whatsapp.net"
    await adapter.disconnect()


def test_adapter_effective_reply_prefix_default(monkeypatch):
    """Default self-chat-mode prefix is the harness's branded default."""
    monkeypatch.delenv("WHATSAPP_MODE", raising=False)
    monkeypatch.delenv("WHATSAPP_REPLY_PREFIX", raising=False)
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url="http://127.0.0.1:3001",
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    assert adapter._effective_reply_prefix() == DEFAULT_REPLY_PREFIX


def test_adapter_effective_reply_prefix_env_override(monkeypatch):
    monkeypatch.setenv("WHATSAPP_MODE", "self-chat")
    monkeypatch.setenv("WHATSAPP_REPLY_PREFIX", "MY PREFIX\\n")
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url="http://127.0.0.1:3001",
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    # Backslash-n is decoded.
    assert adapter._effective_reply_prefix() == "MY PREFIX\n"


def test_adapter_effective_reply_prefix_empty_in_bot_mode(monkeypatch):
    """Bot mode: no prefix (the bot has its own number, prefix is redundant)."""
    monkeypatch.setenv("WHATSAPP_MODE", "bot")
    adapter = WhatsAppAdapter(
        account_id="alex",
        bridge_url="http://127.0.0.1:3001",
        bound_agent_id="alex",
        allowed_owners=["1234567890"],
    )
    assert adapter._effective_reply_prefix() == ""


# --------------------------------------------------------------------------- #
# WhatsAppBridgeManager tests
# --------------------------------------------------------------------------- #


async def test_bridge_manager_graceful_skip_when_node_missing(tmp_path):
    """``shutil.which('node')`` returning None → start() returns False, no raise."""
    manager = WhatsAppBridgeManager(bridge_dir=tmp_path, port=3001)
    with patch("harness.gateway.platforms.whatsapp.shutil.which", return_value=None):
        ok = await manager.start([
            WhatsAppAccountConfig(account_id="alex", session_dir=str(tmp_path / "s")),
        ])
    assert ok is False


async def test_bridge_manager_graceful_skip_when_bridge_script_missing(tmp_path):
    """No bridge.js in the directory → start() returns False."""
    manager = WhatsAppBridgeManager(bridge_dir=tmp_path, port=3001)
    # 'node' is present (we don't care what `which` returns — set to a path).
    with patch(
        "harness.gateway.platforms.whatsapp.shutil.which",
        return_value="/usr/bin/node",
    ):
        ok = await manager.start([
            WhatsAppAccountConfig(account_id="alex", session_dir=str(tmp_path / "s")),
        ])
    assert ok is False


async def test_bridge_manager_no_accounts_returns_false(tmp_path):
    """Empty accounts list = nothing to do."""
    manager = WhatsAppBridgeManager(bridge_dir=tmp_path, port=3001)
    ok = await manager.start([])
    assert ok is False


async def test_bridge_manager_writes_accounts_config_json(tmp_path):
    """When the manager would spawn, the tmp config JSON has the right shape.

    We can't actually spawn `node` in a unit test, so we capture the
    subprocess.Popen invocation and assert on the config file written
    just before it.
    """
    # The bridge dir + bridge.js have to exist for start() to even try.
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "bridge.js").write_text("// stub", encoding="utf-8")

    manager = WhatsAppBridgeManager(bridge_dir=bridge_dir, port=3099)
    accounts = [
        WhatsAppAccountConfig(
            account_id="alex", session_dir=str(tmp_path / "alex-sess"),
        ),
        WhatsAppAccountConfig(
            account_id="sam", session_dir=str(tmp_path / "sam-sess"),
        ),
    ]

    captured_config_path: list[Path] = []
    captured_config_payload: list[dict] = []

    class _StubProc:
        """Fake Popen: claims to be alive forever (poll returns None)."""

        def __init__(self, *args, **kwargs):
            self.returncode = None
            self.pid = 99999
            # Capture the accounts config file the manager wrote.
            for idx, arg in enumerate(args[0]):
                if arg == "--accounts-config":
                    p = Path(args[0][idx + 1])
                    captured_config_path.append(p)
                    captured_config_payload.append(
                        json.loads(p.read_text(encoding="utf-8"))
                    )
                    break

        def poll(self):
            return self.returncode

        def send_signal(self, *_a, **_k):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

    # The /health probe never succeeds in this test (no real bridge HTTP
    # server). To avoid waiting 30 real seconds we replace _StubProc.poll
    # with a counter that returns 0 (exited) after a couple of iterations,
    # so the manager bails on "bridge process exited early" instead of
    # timing out.
    original_init = _StubProc.__init__

    def _wrapped_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        # On the 3rd poll() invocation, claim the process has exited.
        self._poll_count = 0

        def _counted_poll(s=self):
            s._poll_count += 1
            if s._poll_count >= 3:
                s.returncode = 0  # also set returncode so manager's log fmt works
                return 0  # claim clean exit so the manager logs + returns False
            return None
        self.poll = _counted_poll

    _StubProc.__init__ = _wrapped_init  # type: ignore[method-assign]

    with patch(
        "harness.gateway.platforms.whatsapp.shutil.which",
        return_value="/usr/bin/node",
    ), patch(
        "harness.gateway.platforms.whatsapp.subprocess.Popen",
        side_effect=_StubProc,
    ):
        ok = await manager.start(accounts)

    # The manager wrote the accounts config before spawning.
    assert len(captured_config_path) == 1
    assert captured_config_payload[0] == {
        "accounts": [
            {"account_id": "alex", "session_dir": str(tmp_path / "alex-sess")},
            {"account_id": "sam", "session_dir": str(tmp_path / "sam-sess")},
        ]
    }
    assert ok is False  # /health never succeeded; manager returned False
    # The manager cleans up the tmp config on failure.
    assert not captured_config_path[0].exists()


# --------------------------------------------------------------------------- #
# pair_whatsapp.py CLI smoke
# --------------------------------------------------------------------------- #


def test_pair_whatsapp_help_prints_clean_usage():
    """`python scripts/pair_whatsapp.py --help` exits 0 with clean output."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [".venv/bin/python", "scripts/pair_whatsapp.py", "--help"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0
    assert "--agent-id" in result.stdout
    assert "WhatsApp" in result.stdout or "whatsapp" in result.stdout.lower()


def test_pair_whatsapp_dry_run_with_mocked_subprocess(monkeypatch, tmp_path):
    """End-to-end pair flow with subprocess.run + node version mocked."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    # Pre-create the agent directory (the script validates this).
    (tmp_path / "agents" / "sue_alex").mkdir(parents=True)
    # Pre-create the bridge dir + bridge.js + node_modules dir (so the
    # script's preflight passes).
    bridge_dir = tmp_path / "fake-bridge"
    bridge_dir.mkdir()
    (bridge_dir / "bridge.js").write_text("// stub", encoding="utf-8")
    (bridge_dir / "node_modules").mkdir()

    # Mock Node version check + the pair-only subprocess invocation.
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        # `node --version` returns v18 quickly.
        if isinstance(cmd, list) and len(cmd) >= 2 and cmd[1] == "--version":
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="v18.19.0\n", stderr=""
            )
        # The `node bridge.js --pair-only ...` invocation succeeds (exit 0).
        if isinstance(cmd, list) and "--pair-only" in cmd:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        shutil, "which", lambda name: "/fake/node" if name == "node" else None
    )

    # Import + run main directly to avoid spawning a subprocess for the script.
    from scripts.pair_whatsapp import main

    rc = main([
        "--agent-id", "sue_alex",
        "--bridge-dir", str(bridge_dir),
    ])
    assert rc == 0

    # Pool state reflects the successful pairing.
    pool = WhatsAppAccountPool(path=tmp_path / "bot_pool" / "whatsapp.yaml")
    entry = pool.lookup("sue_alex")
    assert entry is not None
    assert entry.paired is True
    assert entry.assigned_to == "sue_alex"


def test_pair_whatsapp_fails_when_agent_dir_missing(monkeypatch, tmp_path):
    """No agents/<id>/ → fail with guidance."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    # No agent dir, no bridge dir.
    bridge_dir = tmp_path / "fake-bridge"
    bridge_dir.mkdir()
    (bridge_dir / "bridge.js").write_text("// stub", encoding="utf-8")
    (bridge_dir / "node_modules").mkdir()
    monkeypatch.setattr(
        shutil, "which", lambda name: "/fake/node" if name == "node" else None
    )
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, *a, **k: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="v18.19.0\n", stderr=""
        ),
    )

    from scripts.pair_whatsapp import main

    rc = main(["--agent-id", "ghost", "--bridge-dir", str(bridge_dir)])
    assert rc != 0


def test_pair_whatsapp_fails_when_node_missing(monkeypatch, tmp_path):
    """`node` not on PATH → fail with install guidance."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    (tmp_path / "agents" / "sue_alex").mkdir(parents=True)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    from scripts.pair_whatsapp import main

    rc = main(["--agent-id", "sue_alex"])
    assert rc != 0


# --------------------------------------------------------------------------- #
# Bridge JS syntax check
# --------------------------------------------------------------------------- #


def test_bridge_js_syntax_check():
    """`node --check scripts/whatsapp-bridge/bridge.js` exits 0."""
    repo_root = Path(__file__).resolve().parent.parent
    bridge_js = repo_root / "scripts" / "whatsapp-bridge" / "bridge.js"
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    result = subprocess.run(
        ["node", "--check", str(bridge_js)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"bridge.js syntax check failed:\n{result.stderr}\n{result.stdout}"
    )


def test_allowlist_js_syntax_check():
    """`node --check scripts/whatsapp-bridge/allowlist.js` exits 0."""
    repo_root = Path(__file__).resolve().parent.parent
    allow_js = repo_root / "scripts" / "whatsapp-bridge" / "allowlist.js"
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    result = subprocess.run(
        ["node", "--check", str(allow_js)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"allowlist.js syntax check failed:\n{result.stderr}\n{result.stdout}"
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


async def _wait_for(predicate, interval: float = 0.1) -> None:
    """Wait until predicate() is truthy. Caller wraps in asyncio.wait_for."""
    while not predicate():
        await asyncio.sleep(interval)
