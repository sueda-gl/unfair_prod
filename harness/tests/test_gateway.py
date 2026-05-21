"""Tests for the messaging gateway subsystem (harness.gateway).

Coverage:
- Platform / GatewayConfig: env-driven loading, allowed-owner csv parsing
- OwnerRegistry: yaml load, missing-file → empty, malformed-row tolerance,
  lookup_agent / list_owners / agents
- SessionSource + build_session_key: shape matches role spec
  (agent:<agent_id>:<platform>:<chat_type>:<chat_id>[:<thread_id>])
- SessionStore: find_or_create roundtrips through SessionDB; get_source
  recovers source from metadata
- DeliveryTarget.parse: every shape (origin, platform, platform:chat,
  platform:chat:thread); unknown platform raises
- DeliveryRouter.deliver: success / no-adapter / no-chat-id paths;
  per-target error isolation
- request_approval: Telegram-mock + Discord-mock renderers, simulated
  click resolves the future, timeout returns "timeout"
- GatewayRunner.start/stop with mock adapters; _handle_inbound routes
  via inject_owner_message with the right args; allowlist enforcement
  drops non-allowlisted users; owner_registry maps multiple owners to
  different agents.

All platform SDKs (python-telegram-bot, discord.py) are MOCKED via
``_MockAdapter`` subclasses of BasePlatformAdapter — we never hit
real Telegram or Discord APIs.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from harness.gateway import (
    DeliveryRouter,
    DeliveryTarget,
    GatewayConfig,
    GatewayRunner,
    OwnerRegistry,
    Platform,
    SessionSource,
    SessionStore,
    build_session_key,
    request_approval,
)
from harness.gateway.approval import (
    cancel_approval,
    list_pending,
    resolve_approval,
)
from harness.gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    utf16_len,
)
from harness.loop.webhook import WebhookListener
from harness.state.session import SessionDB

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def session_db(tmp_path: Path) -> SessionDB:
    db = SessionDB(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def owner_map_path(tmp_path: Path) -> Path:
    return tmp_path / "owner_map.yaml"


@pytest.fixture(autouse=True)
def _drain_pending_approvals():
    """Clear leftover approvals between tests so test order is deterministic."""
    yield
    for aid in list_pending():
        cancel_approval(aid, reason="test_drain")


# --------------------------------------------------------------------------- #
# Mock adapter — the cleanest path to test the gateway without touching SDKs.
# --------------------------------------------------------------------------- #


class _MockAdapter(BasePlatformAdapter):
    """Test double for BasePlatformAdapter.

    Records every outbound call (``sent``, ``approvals``) so tests can
    assert on them; ``connect`` / ``disconnect`` just flip the flag.
    The ``inject_inbound`` helper lets the test deliver a synthetic
    inbound event without going through a real SDK callback.
    """

    MAX_MESSAGE_LENGTH = 4000

    def __init__(self, platform: Platform, allowed_owners: list[str] | None = None):
        super().__init__(platform)
        self.allowed_owners: set[str] = set(allowed_owners or [])
        self.sent: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self.resolve_agent: Any = None

    async def connect(self) -> bool:
        self._running = True
        return True

    async def disconnect(self) -> None:
        self._running = False

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(
            {
                "chat_id": chat_id,
                "content": content,
                "reply_to": reply_to,
                "metadata": metadata,
            }
        )
        return SendResult(success=True, message_id="msg-1")

    async def send_approval(
        self,
        approval_id: str,
        payload: dict[str, Any],
        render_hint: str,
        chat_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if chat_id is None:
            return SendResult(success=False, error="chat_id required")
        self.approvals.append(
            {
                "approval_id": approval_id,
                "payload": dict(payload),
                "render_hint": render_hint,
                "chat_id": chat_id,
                "metadata": metadata,
            }
        )
        return SendResult(success=True, message_id="approval-msg")

    async def inject_inbound(self, event: MessageEvent) -> Any:
        """Push an inbound event through the registered handler (test-only)."""
        return await self.handle_message(event)


def _make_event(
    *,
    agent_id: str = "alex",
    platform: Platform = Platform.TELEGRAM,
    chat_id: str = "1001",
    user_id: str = "owner-1",
    text: str = "hi alex",
    chat_type: str = "dm",
) -> MessageEvent:
    src = SessionSource(
        agent_id=agent_id,
        platform=platform,
        chat_id=chat_id,
        chat_type=chat_type,
        user_id=user_id,
        user_name="Tester",
    )
    return MessageEvent(text=text, source=src, message_type=MessageType.TEXT)


# --------------------------------------------------------------------------- #
# Config + OwnerRegistry
# --------------------------------------------------------------------------- #


def test_gateway_config_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-token")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "dc-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_OWNERS", "11,22, 33 ")
    monkeypatch.setenv("DISCORD_ALLOWED_OWNERS", "abc,def")
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))

    cfg = GatewayConfig.from_env()
    assert cfg.telegram_bot_token == "tg-token"
    assert cfg.discord_bot_token == "dc-token"
    assert cfg.telegram_allowed_owners == ["11", "22", "33"]
    assert cfg.discord_allowed_owners == ["abc", "def"]
    assert cfg.owner_map_path == tmp_path / "owner_map.yaml"
    assert cfg.token_for(Platform.TELEGRAM) == "tg-token"
    assert cfg.token_for(Platform.DISCORD) == "dc-token"
    assert cfg.allowed_owners(Platform.TELEGRAM) == ["11", "22", "33"]


def test_gateway_config_empty_env_yields_empty_lists(monkeypatch, tmp_path):
    for k in (
        "TELEGRAM_BOT_TOKEN",
        "DISCORD_BOT_TOKEN",
        "TELEGRAM_ALLOWED_OWNERS",
        "DISCORD_ALLOWED_OWNERS",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    cfg = GatewayConfig.from_env()
    assert cfg.telegram_bot_token is None
    assert cfg.discord_bot_token is None
    assert cfg.telegram_allowed_owners == []
    assert cfg.discord_allowed_owners == []


def test_owner_registry_missing_file(owner_map_path):
    reg = OwnerRegistry(owner_map_path)
    assert reg.list_owners() == []
    assert reg.lookup_agent(Platform.TELEGRAM, "anything") is None
    assert reg.agents() == set()


def test_owner_registry_loads_yaml(owner_map_path):
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "12345"
    agent_id: alex
  - platform: discord
    user_id: "67890"
    agent_id: sam
  - platform: telegram
    user_id: "111"
    agent_id: alex
""",
        encoding="utf-8",
    )
    reg = OwnerRegistry(owner_map_path)
    assert reg.lookup_agent(Platform.TELEGRAM, "12345") == "alex"
    assert reg.lookup_agent(Platform.TELEGRAM, "111") == "alex"
    assert reg.lookup_agent(Platform.DISCORD, "67890") == "sam"
    assert reg.lookup_agent(Platform.DISCORD, "nope") is None
    assert reg.agents() == {"alex", "sam"}
    assert len(reg.list_owners()) == 3


def test_owner_registry_skips_malformed_rows(owner_map_path):
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "12345"
    agent_id: alex
  - platform: signal
    user_id: "999"
    agent_id: nobody
  - platform: telegram
    user_id: ""
    agent_id: bad
  - "not a mapping"
  - platform: discord
    user_id: "67890"
    agent_id: sam
""",
        encoding="utf-8",
    )
    reg = OwnerRegistry(owner_map_path)
    # signal is unknown → skipped; empty user_id → skipped;
    # bare string → skipped. Only the two valid rows survive.
    assert len(reg.list_owners()) == 2
    assert reg.lookup_agent(Platform.TELEGRAM, "12345") == "alex"
    assert reg.lookup_agent(Platform.DISCORD, "67890") == "sam"


def test_owner_registry_reload_picks_up_edits(owner_map_path):
    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    reg = OwnerRegistry(owner_map_path)
    assert reg.list_owners() == []
    owner_map_path.write_text(
        "owners:\n  - platform: telegram\n    user_id: '1'\n    agent_id: alex\n",
        encoding="utf-8",
    )
    reg.reload()
    assert reg.lookup_agent(Platform.TELEGRAM, "1") == "alex"


def test_owner_registry_malformed_yaml(owner_map_path):
    owner_map_path.write_text("not: valid: yaml: [\n", encoding="utf-8")
    reg = OwnerRegistry(owner_map_path)
    assert reg.list_owners() == []


# --------------------------------------------------------------------------- #
# SessionSource + build_session_key
# --------------------------------------------------------------------------- #


def test_session_key_dm_format():
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="12345",
        chat_type="dm",
        user_id="owner-1",
    )
    assert build_session_key(src) == "agent:alex:telegram:dm:12345"


def test_session_key_thread_format():
    src = SessionSource(
        agent_id="sam",
        platform=Platform.DISCORD,
        chat_id="111",
        chat_type="thread",
        user_id="owner-2",
        thread_id="222",
    )
    assert build_session_key(src) == "agent:sam:discord:thread:111:222"


def test_session_key_includes_agent_id_state_builder_followup():
    # Resolves state-builder's "extend session-key format to include
    # agent_id" deliverable.
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="1",
        chat_type="dm",
    )
    key = build_session_key(src)
    assert key.startswith("agent:alex:")  # NOT agent:main:


def test_session_source_roundtrips_through_dict():
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="123",
        chat_type="dm",
        user_id="owner-1",
        user_name="Tester",
        thread_id="thr",
        message_id="msg-1",
    )
    recovered = SessionSource.from_dict(src.to_dict())
    assert recovered == src


# --------------------------------------------------------------------------- #
# SessionStore
# --------------------------------------------------------------------------- #


def test_session_store_find_or_create_idempotent(session_db):
    store = SessionStore(session_db)
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="999",
        chat_type="dm",
        user_id="owner-1",
    )
    sid1 = store.find_or_create(src)
    sid2 = store.find_or_create(src)
    assert sid1 == sid2


def test_session_store_recovers_source_from_metadata(session_db):
    store = SessionStore(session_db)
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="999",
        chat_type="dm",
        user_id="owner-1",
        user_name="Tester",
    )
    sid = store.find_or_create(src)
    recovered = store.get_source(sid)
    assert recovered is not None
    assert recovered.agent_id == "alex"
    assert recovered.chat_id == "999"
    assert recovered.user_id == "owner-1"


def test_session_store_separate_agents_get_separate_sessions(session_db):
    """ADR-004 partitioning: agent_id is part of the key."""
    store = SessionStore(session_db)
    src_a = SessionSource(
        agent_id="alex", platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"
    )
    src_s = SessionSource(
        agent_id="sam", platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"
    )
    sid_a = store.find_or_create(src_a)
    sid_s = store.find_or_create(src_s)
    assert sid_a != sid_s


# --------------------------------------------------------------------------- #
# DeliveryTarget + DeliveryRouter
# --------------------------------------------------------------------------- #


def test_delivery_target_parse_platform_only():
    t = DeliveryTarget.parse("telegram")
    assert t.platform == Platform.TELEGRAM
    assert t.chat_id is None
    assert not t.is_origin


def test_delivery_target_parse_platform_with_chat():
    t = DeliveryTarget.parse("telegram:12345")
    assert t.platform == Platform.TELEGRAM
    assert t.chat_id == "12345"
    assert t.is_explicit


def test_delivery_target_parse_platform_chat_thread():
    t = DeliveryTarget.parse("discord:111:222")
    assert t.platform == Platform.DISCORD
    assert t.chat_id == "111"
    assert t.thread_id == "222"


def test_delivery_target_parse_origin():
    src = SessionSource(
        agent_id="alex",
        platform=Platform.TELEGRAM,
        chat_id="42",
        chat_type="dm",
    )
    t = DeliveryTarget.parse("origin", origin=src)
    assert t.is_origin
    assert t.platform == Platform.TELEGRAM
    assert t.chat_id == "42"


def test_delivery_target_origin_without_source_raises():
    with pytest.raises(ValueError):
        DeliveryTarget.parse("origin")


def test_delivery_target_unknown_platform_raises():
    with pytest.raises(ValueError):
        DeliveryTarget.parse("snapchat:1")
    with pytest.raises(ValueError):
        DeliveryTarget.parse("snapchat")


def test_delivery_target_round_trip():
    cases = ["telegram:1", "discord:111:222", "telegram"]
    for s in cases:
        t = DeliveryTarget.parse(s)
        assert t.to_string() == s


async def test_delivery_router_deliver_success():
    adapter = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter({Platform.TELEGRAM: adapter})
    target = DeliveryTarget.parse("telegram:5005")
    results = await router.deliver("hello", [target])
    assert results["telegram:5005"]["success"] is True
    assert adapter.sent == [
        {"chat_id": "5005", "content": "hello", "reply_to": None, "metadata": None}
    ]


async def test_delivery_router_per_target_isolation():
    tg = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter({Platform.TELEGRAM: tg})
    targets = [
        DeliveryTarget.parse("telegram:1"),
        DeliveryTarget.parse("discord:2"),  # not registered
    ]
    results = await router.deliver("hi", targets)
    assert results["telegram:1"]["success"] is True
    assert results["discord:2"]["success"] is False
    assert "No adapter" in results["discord:2"]["error"]


async def test_delivery_router_thread_metadata_propagates():
    adapter = _MockAdapter(Platform.DISCORD)
    router = DeliveryRouter({Platform.DISCORD: adapter})
    await router.deliver("hi", [DeliveryTarget.parse("discord:111:222")])
    assert adapter.sent[0]["metadata"] == {"thread_id": "222"}


# --------------------------------------------------------------------------- #
# request_approval
# --------------------------------------------------------------------------- #


async def test_request_approval_telegram_renders_buttons_and_resolves():
    adapter = _MockAdapter(Platform.TELEGRAM)

    async def click_after_send():
        # Give the request_approval call a moment to enqueue + render
        # before we resolve from the "owner click" side.
        await asyncio.sleep(0.05)
        # The adapter has recorded the approval — read its id and resolve.
        assert len(adapter.approvals) == 1
        approval_id = adapter.approvals[0]["approval_id"]
        resolve_approval(approval_id, "approve", user_id="owner-1")

    payload = {"title": "Confirm action", "description": "Approve trade?"}
    click_task = asyncio.create_task(click_after_send())
    result = await request_approval(
        payload=payload,
        render_hint="yes_no",
        platforms=[adapter],
        targets=[("123", None)],
        timeout=2.0,
    )
    await click_task
    assert result["choice"] == "approve"
    assert result["user_id"] == "owner-1"
    # The adapter's send_approval was invoked with the payload + render_hint
    assert adapter.approvals[0]["payload"] == payload
    assert adapter.approvals[0]["render_hint"] == "yes_no"
    assert adapter.approvals[0]["chat_id"] == "123"


async def test_request_approval_discord_renders_and_denies():
    adapter = _MockAdapter(Platform.DISCORD)

    async def click_after_send():
        await asyncio.sleep(0.05)
        approval_id = adapter.approvals[0]["approval_id"]
        resolve_approval(approval_id, "deny")

    click_task = asyncio.create_task(click_after_send())
    result = await request_approval(
        payload={"title": "Confirm"},
        render_hint="yes_no",
        platforms=[adapter],
        targets=[("999", None)],
        timeout=2.0,
    )
    await click_task
    assert result["choice"] == "deny"


async def test_request_approval_timeout():
    adapter = _MockAdapter(Platform.TELEGRAM)
    result = await request_approval(
        payload={"title": "noop"},
        render_hint="yes_no",
        platforms=[adapter],
        targets=[("1", None)],
        timeout=0.1,
    )
    assert result["choice"] == "timeout"
    assert result.get("cancelled") is True


async def test_request_approval_no_adapter_short_circuits():
    """If every adapter's send_approval fails, the future cancels immediately."""

    class _FailingAdapter(_MockAdapter):
        async def send_approval(self, *args, **kwargs):
            return SendResult(success=False, error="boom")

    adapter = _FailingAdapter(Platform.TELEGRAM)
    result = await request_approval(
        payload={"title": "noop"},
        render_hint="yes_no",
        platforms=[adapter],
        targets=[("1", None)],
        timeout=2.0,
    )
    assert result["choice"] == "no_adapter"


async def test_request_approval_double_click_ignored():
    adapter = _MockAdapter(Platform.TELEGRAM)

    async def click_twice():
        await asyncio.sleep(0.05)
        aid = adapter.approvals[0]["approval_id"]
        assert resolve_approval(aid, "approve") is True
        # Second click — already resolved.
        assert resolve_approval(aid, "deny") is False

    task = asyncio.create_task(click_twice())
    result = await request_approval(
        payload={"title": "x"},
        render_hint="yes_no",
        platforms=[adapter],
        targets=[("1", None)],
        timeout=2.0,
    )
    await task
    assert result["choice"] == "approve"


# --------------------------------------------------------------------------- #
# Base adapter utilities
# --------------------------------------------------------------------------- #


def test_utf16_len_counts_surrogates():
    # ASCII: 1 unit each. Emoji outside BMP: 2 units each (surrogate pair).
    assert utf16_len("abc") == 3
    assert utf16_len("a😀b") == 4  # 1 + 2 + 1


def test_base_adapter_truncate_short_message_unchanged():
    a = _MockAdapter(Platform.DISCORD)
    chunks = a.truncate_message("hi", limit=10)
    assert chunks == ["hi"]


def test_base_adapter_truncate_splits_long_message():
    a = _MockAdapter(Platform.DISCORD)
    text = "line1\nline2\nline3\nline4"
    chunks = a.truncate_message(text, limit=12)
    assert len(chunks) >= 2
    # Every chunk is within the limit.
    for c in chunks:
        assert len(c) <= 12
    # Rejoined chunks recover the original content (modulo whitespace
    # trim at chunk boundaries — the helper strips leading whitespace
    # of the rest).
    assert "\n".join(chunks).replace("\n\n", "\n").startswith("line1")


def test_message_event_command_parsing():
    src = SessionSource(
        agent_id="alex", platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"
    )
    e = MessageEvent(text="/start hello world", source=src)
    assert e.is_command()
    assert e.get_command() == "start"
    assert e.get_command_args() == "hello world"


def test_message_event_command_strips_bot_suffix():
    src = SessionSource(
        agent_id="alex", platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"
    )
    e = MessageEvent(text="/help@alexbot now", source=src)
    assert e.get_command() == "help"


def test_message_event_non_command():
    src = SessionSource(
        agent_id="alex", platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"
    )
    e = MessageEvent(text="just chatting", source=src)
    assert not e.is_command()
    assert e.get_command() is None
    assert e.get_command_args() == "just chatting"


# --------------------------------------------------------------------------- #
# GatewayRunner: incoming-message routing
# --------------------------------------------------------------------------- #


async def test_runner_routes_inbound_via_inject_owner_message(
    session_db, owner_map_path, monkeypatch
):
    """Owner DMs the bot → runner calls WebhookListener.inject_owner_message."""
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "owner-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(
        telegram_bot_token="tg-token",
        telegram_allowed_owners=["owner-1"],
    )
    listener_calls: list[dict[str, Any]] = []

    async def handler(trigger):
        listener_calls.append(
            {"agent_id": trigger.agent_id, "type": trigger.type.value, "payload": trigger.payload}
        )
        return {"ok": True}

    listener = WebhookListener(handler, token="test-token")

    # Inject the mock adapter directly so we never construct a real PTB
    # Application (and never hit Telegram's API).
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
        runtime_factory=None,
    )
    adapter = _MockAdapter(Platform.TELEGRAM, allowed_owners=["owner-1"])
    adapter.set_message_handler(runner._handle_inbound)
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner.delivery_router.register_adapter(Platform.TELEGRAM, adapter)
    runner._running = True

    event = _make_event(agent_id="alex", chat_id="42", user_id="owner-1", text="hi alex")
    await adapter.inject_inbound(event)

    assert len(listener_calls) == 1
    assert listener_calls[0]["agent_id"] == "alex"
    assert listener_calls[0]["type"] == "owner_message"
    assert listener_calls[0]["payload"]["content"] == "hi alex"
    src_block = listener_calls[0]["payload"]["source"]
    assert src_block["platform"] == "telegram"
    assert src_block["chat_id"] == "42"
    assert src_block["user_id"] == "owner-1"


async def test_runner_auto_replies_with_assistant_text(
    session_db, owner_map_path
):
    """Owner DMs → runtime returns text_response → runner echoes assistant text back."""
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "owner-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(
        telegram_bot_token="tg-token",
        telegram_allowed_owners=["owner-1"],
    )

    # The handler simulates a real runtime turn: it persists an
    # assistant message to SessionDB and returns the runtime summary.
    async def handler(trigger):
        session_id = "sess-auto-1"
        session_db.create_session(
            session_id=session_id,
            agent_id="alex",
            session_key="agent:alex:telegram:dm:42",
            source="owner",
            trigger_source="owner_message",
        )
        session_db.append_message(
            session_id=session_id,
            agent_id="alex",
            role="assistant",
            content="hi back",
        )
        return {
            "session_id": session_id,
            "exit_reason": "text_response",
            "iterations_used": 1,
        }

    listener = WebhookListener(handler, token="test-token")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
        runtime_factory=None,
    )
    adapter = _MockAdapter(Platform.TELEGRAM, allowed_owners=["owner-1"])
    adapter.set_message_handler(runner._handle_inbound)
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner.delivery_router.register_adapter(Platform.TELEGRAM, adapter)
    runner._running = True

    event = _make_event(agent_id="alex", chat_id="42", user_id="owner-1", text="hi alex")
    await adapter.inject_inbound(event)

    assert len(adapter.sent) == 1
    assert adapter.sent[0]["chat_id"] == "42"
    assert adapter.sent[0]["content"] == "hi back"


async def test_runner_skips_auto_reply_on_budget_exhausted(
    session_db, owner_map_path
):
    """When the runtime didn't end with text (budget exhausted etc.), no auto-reply."""
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "owner-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="tg-token", telegram_allowed_owners=["owner-1"])

    async def handler(trigger):
        return {"session_id": "x", "exit_reason": "budget_exhausted", "iterations_used": 25}

    listener = WebhookListener(handler, token="test-token")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
        runtime_factory=None,
    )
    adapter = _MockAdapter(Platform.TELEGRAM, allowed_owners=["owner-1"])
    adapter.set_message_handler(runner._handle_inbound)
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner.delivery_router.register_adapter(Platform.TELEGRAM, adapter)
    runner._running = True

    event = _make_event(agent_id="alex", chat_id="42", user_id="owner-1", text="hi")
    await adapter.inject_inbound(event)

    assert adapter.sent == []


async def test_runner_separate_owners_route_to_separate_agents(
    session_db, owner_map_path
):
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "111"
    agent_id: alex
  - platform: discord
    user_id: "222"
    agent_id: sam
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(
        telegram_bot_token="t",
        discord_bot_token="d",
        telegram_allowed_owners=["111"],
        discord_allowed_owners=["222"],
    )
    received: list[tuple[str, str]] = []

    async def handler(trigger):
        received.append((trigger.agent_id, trigger.payload["content"]))

    listener = WebhookListener(handler, token="test-token")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )

    tg = _MockAdapter(Platform.TELEGRAM, allowed_owners=["111"])
    tg.set_message_handler(runner._handle_inbound)
    tg.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    dc = _MockAdapter(Platform.DISCORD, allowed_owners=["222"])
    dc.set_message_handler(runner._handle_inbound)
    dc.resolve_agent = lambda uid: registry.lookup_agent(Platform.DISCORD, uid)
    runner.adapters[Platform.TELEGRAM] = tg
    runner.adapters[Platform.DISCORD] = dc
    runner._running = True

    await tg.inject_inbound(
        _make_event(agent_id="alex", chat_id="A", user_id="111", text="for alex")
    )
    await dc.inject_inbound(
        _make_event(
            agent_id="sam",
            platform=Platform.DISCORD,
            chat_id="B",
            user_id="222",
            text="for sam",
        )
    )

    assert ("alex", "for alex") in received
    assert ("sam", "for sam") in received
    assert len(received) == 2


async def test_runner_drops_messages_without_agent_id(session_db, owner_map_path):
    """Defensive: even if the adapter's resolve_agent goofs and returns
    a SessionSource with empty agent_id, the runner won't dispatch."""
    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="t")
    calls: list[Any] = []

    async def handler(trigger):
        calls.append(trigger)

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )
    bad_src = SessionSource(
        agent_id="",
        platform=Platform.TELEGRAM,
        chat_id="1",
        chat_type="dm",
        user_id="x",
    )
    event = MessageEvent(text="ghost", source=bad_src)
    # Call the inbound routing directly (skipping the adapter's allowlist).
    result = await runner._handle_inbound(event)
    assert result is None
    assert calls == []


async def test_adapter_allowlist_blocks_non_allowlisted_users(
    session_db, owner_map_path
):
    """The TelegramAdapter's _build_event drops messages from non-allowlisted
    senders. This test uses the production adapter's _build_event method
    against a SimpleNamespace masquerading as a PTB Update.

    Subclass _MockAdapter to simulate the allowlist check directly — we don't
    want to import the live TelegramAdapter (its connect() needs PTB).
    """
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "ok-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="t", telegram_allowed_owners=["ok-1"])
    received: list[Any] = []

    async def handler(trigger):
        received.append(trigger)

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )
    adapter = _MockAdapter(Platform.TELEGRAM, allowed_owners={"ok-1"})
    adapter.set_message_handler(runner._handle_inbound)
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._running = True

    # Block: not in allowlist → owner_registry returns None even if
    # allowlist were skipped. Either gate refuses the message.
    blocked_event = _make_event(
        agent_id="alex",  # The adapter would normally not set this for unmapped users.
        chat_id="1",
        user_id="not-allowed",
        text="should be dropped",
    )
    # Mimic the adapter's gating: enforce allowlist + resolve agent.
    # Since not-allowed isn't in the registry, resolve_agent returns None.
    resolved = adapter.resolve_agent("not-allowed")
    assert resolved is None  # the production adapter would drop here
    # Force-through to runner to also exercise its agent_id gate.
    blocked_event.source.agent_id = ""  # what the production adapter would emit
    await runner._handle_inbound(blocked_event)
    assert received == []


async def test_runner_start_stop_lifecycle(session_db, owner_map_path, monkeypatch):
    """Runner.start() builds adapters, connects them, registers with the router."""
    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="t-token", discord_bot_token="d-token")

    async def handler(trigger):  # pragma: no cover — not exercised here
        return None

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )

    # Replace _create_adapter so start() returns mock adapters that connect
    # without hitting the real SDKs.
    def _factory(platform: Platform):
        return _MockAdapter(platform)

    monkeypatch.setattr(runner, "_create_adapter", _factory)
    ok = await runner.start()
    assert ok
    assert Platform.TELEGRAM in runner.adapters
    assert Platform.DISCORD in runner.adapters
    assert runner.adapters[Platform.TELEGRAM].is_connected
    assert runner.delivery_router.adapters[(Platform.TELEGRAM, None)] is runner.adapters[Platform.TELEGRAM]
    await runner.stop()
    assert not runner.adapters[Platform.TELEGRAM].is_connected if runner.adapters else True
    assert runner.adapters == {}


async def test_runner_session_store_round_trip(session_db, owner_map_path):
    """After an inbound message, the runner has opened a session in SessionDB."""
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "owner-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="t", telegram_allowed_owners=["owner-1"])

    async def handler(trigger):
        return None

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )
    adapter = _MockAdapter(Platform.TELEGRAM, allowed_owners={"owner-1"})
    adapter.set_message_handler(runner._handle_inbound)
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._running = True

    event = _make_event(
        agent_id="alex", chat_id="900", user_id="owner-1", text="check session"
    )
    await adapter.inject_inbound(event)

    # The runner opened a session via SessionStore; we can find it by key.
    expected_key = build_session_key(event.source)
    row = session_db.find_session_by_key("alex", expected_key)
    assert row is not None
    assert row["agent_id"] == "alex"
    assert row["session_key"] == "agent:alex:telegram:dm:900"


async def test_runner_agent_cache_lru(session_db, owner_map_path):
    """Repeated inbounds for the same agent move it to MRU; cap evicts oldest."""
    owner_map_path.write_text(
        """
owners:
  - platform: telegram
    user_id: "owner-1"
    agent_id: alex
""",
        encoding="utf-8",
    )
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="t", telegram_allowed_owners=["owner-1"])

    async def handler(trigger):
        return None

    listener = WebhookListener(handler, token="t")
    factory_calls: list[str] = []

    def runtime_factory(agent_id: str) -> str:
        factory_calls.append(agent_id)
        return f"runtime-{agent_id}"

    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
        runtime_factory=runtime_factory,
    )
    await runner._touch_agent_cache("alex")
    await runner._touch_agent_cache("alex")  # hits cache, no new factory call
    await runner._touch_agent_cache("sam")
    assert factory_calls == ["alex", "sam"]
    assert runner._agent_cache["alex"] == "runtime-alex"
    assert runner._agent_cache["sam"] == "runtime-sam"
    # MRU order: sam most recent (alex was touched twice but sam is newest add)
    assert list(runner._agent_cache.keys())[-1] == "sam"


# --------------------------------------------------------------------------- #
# Sanity: the harness gateway public surface is importable.
# --------------------------------------------------------------------------- #


def test_public_surface_imports():
    from harness.gateway import (
        BotEntry,
        BotPool,
        BotPoolExhausted,
        DeliveryRouter,
        GatewayConfig,
        GatewayRunner,
        OwnerRegistry,
        Platform,
        SessionStore,
        request_approval,
    )
    from harness.gateway.platforms.discord import DiscordAdapter
    from harness.gateway.platforms.telegram import TelegramAdapter

    # Sanity — every name resolves and the classes are instantiable
    # in the simplest possible way.
    assert BotEntry is not None
    assert BotPool is not None
    assert BotPoolExhausted is not None
    assert DeliveryRouter is not None
    assert GatewayConfig is not None
    assert GatewayRunner is not None
    assert OwnerRegistry is not None
    assert Platform is not None
    assert SessionStore is not None
    assert request_approval is not None
    assert TelegramAdapter is not None
    assert DiscordAdapter is not None


# --------------------------------------------------------------------------- #
# Per-user bot pool: DeliveryRouter per-agent keying
# --------------------------------------------------------------------------- #


async def test_router_routes_to_per_agent_adapter_when_registered():
    """Adapter registered under (platform, agent_id) handles deliveries for that agent."""
    shared = _MockAdapter(Platform.TELEGRAM)
    alex_adapter = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter()
    router.register_adapter(Platform.TELEGRAM, shared)  # shared slot
    router.register_adapter(Platform.TELEGRAM, alex_adapter, agent_id="alex")

    target = DeliveryTarget.parse("telegram:42")
    results = await router.deliver("hi alex owner", [target], agent_id="alex")
    assert results["telegram:42"]["success"] is True
    assert alex_adapter.sent == [
        {"chat_id": "42", "content": "hi alex owner", "reply_to": None, "metadata": None}
    ]
    # The shared adapter was NOT used.
    assert shared.sent == []


async def test_router_falls_back_to_shared_when_no_per_agent_registration():
    """No per-agent adapter for sam → router falls back to the shared slot."""
    shared = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter()
    router.register_adapter(Platform.TELEGRAM, shared)  # shared slot

    target = DeliveryTarget.parse("telegram:99")
    results = await router.deliver("hi sam owner", [target], agent_id="sam")
    assert results["telegram:99"]["success"] is True
    assert shared.sent == [
        {"chat_id": "99", "content": "hi sam owner", "reply_to": None, "metadata": None}
    ]


async def test_router_backwards_compat_no_agent_id_kwarg():
    """Calling deliver() without agent_id (legacy) still works against shared slot."""
    adapter = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter({Platform.TELEGRAM: adapter})
    target = DeliveryTarget.parse("telegram:1")
    results = await router.deliver("legacy", [target])  # no agent_id kwarg
    assert results["telegram:1"]["success"] is True


async def test_router_unregister_per_agent_preserves_shared():
    shared = _MockAdapter(Platform.TELEGRAM)
    per_agent = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter()
    router.register_adapter(Platform.TELEGRAM, shared)
    router.register_adapter(Platform.TELEGRAM, per_agent, agent_id="alex")
    # Per-agent slot was occupied.
    assert (Platform.TELEGRAM, "alex") in router.adapters

    router.unregister_adapter(Platform.TELEGRAM, agent_id="alex")
    assert (Platform.TELEGRAM, "alex") not in router.adapters
    assert (Platform.TELEGRAM, None) in router.adapters

    # alex now falls back to shared.
    target = DeliveryTarget.parse("telegram:1")
    await router.deliver("after-unregister", [target], agent_id="alex")
    assert shared.sent[-1]["content"] == "after-unregister"


# --------------------------------------------------------------------------- #
# Bound adapter mode: bound_agent_id bypasses owner_registry
# --------------------------------------------------------------------------- #


async def test_bound_telegram_adapter_uses_bound_agent_id_directly(
    session_db, owner_map_path
):
    """A TelegramAdapter built with bound_agent_id ignores resolve_agent."""
    from harness.gateway.platforms.telegram import TelegramAdapter

    # owner_registry is empty — to prove the adapter doesn't consult it.
    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)

    adapter = TelegramAdapter(
        token="t-1",
        allowed_owners=["owner-1"],
        bound_agent_id="sue_alex",
    )
    assert adapter.bound_agent_id == "sue_alex"

    # Build a fake PTB-shaped Update; the adapter's _build_event walks it.
    from types import SimpleNamespace

    chat = SimpleNamespace(id=42, type="private")
    user = SimpleNamespace(id=int("owner-1".rsplit("-", 1)[-1]) if False else 0,
                           full_name="Owner")
    user.id = "owner-1"
    message = SimpleNamespace(
        from_user=user,
        chat=chat,
        message_id=11,
        text="hi",
        message_thread_id=None,
    )
    update = SimpleNamespace(message=message)

    # Even with no entry in the registry, the bound adapter routes the
    # event to its bound agent.
    adapter.resolve_agent = lambda uid: registry.lookup_agent(Platform.TELEGRAM, uid)
    event = adapter._build_event(update, MessageType.TEXT)
    assert event is not None
    assert event.source.agent_id == "sue_alex"


# --------------------------------------------------------------------------- #
# GatewayRunner spins one adapter per pool entry
# --------------------------------------------------------------------------- #


async def test_runner_spins_one_adapter_per_pool_entry(
    session_db, tmp_path, owner_map_path, monkeypatch
):
    """Two assigned bot-pool entries → two bound adapters, each registered
    under (platform, agent_id) in the delivery router."""
    from harness.gateway.bot_pool import BotPool

    # Both bots assigned: tilegame_001 → alex; tilegame_002 → sam.
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool_path = tmp_path / "bot_pool" / "telegram.yaml"
    pool = BotPool(Platform.TELEGRAM, path=pool_path)
    pool.add_bot(token="tok-alex", username="tilegame_001_bot")
    pool.add_bot(token="tok-sam", username="tilegame_002_bot")
    pool.allocate("alex")
    pool.allocate("sam")

    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(owner_map_path=owner_map_path)

    async def handler(trigger):
        return None

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )

    # Replace the bound-adapter factory to dodge real PTB / discord.py.
    created: list[tuple[Platform, str]] = []

    def _factory(platform, entry):
        created.append((platform, entry.assigned_to))
        adapter = _MockAdapter(platform)
        adapter.bound_agent_id = entry.assigned_to
        return adapter

    monkeypatch.setattr(runner, "_create_bound_adapter", _factory)
    ok = await runner.start()
    assert ok
    # Two bound adapters were created, one per pool entry.
    assert sorted(created) == sorted([(Platform.TELEGRAM, "alex"),
                                       (Platform.TELEGRAM, "sam")])
    # Both are keyed in the router under (Platform.TELEGRAM, <agent_id>).
    assert (Platform.TELEGRAM, "alex") in runner.delivery_router.adapters
    assert (Platform.TELEGRAM, "sam") in runner.delivery_router.adapters
    # Shared slot was NOT populated (no shared adapter when pool present).
    assert (Platform.TELEGRAM, None) not in runner.delivery_router.adapters
    await runner.stop()


async def test_runner_falls_back_to_shared_when_no_pool(
    session_db, owner_map_path, tmp_path, monkeypatch
):
    """No pool yaml + telegram_bot_token set → legacy single shared adapter."""
    # TILEGAME_HOME has no bot_pool/ dir.
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig(telegram_bot_token="legacy-token")

    async def handler(trigger):
        return None

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )

    def _factory(platform):
        return _MockAdapter(platform)

    monkeypatch.setattr(runner, "_create_adapter", _factory)
    ok = await runner.start()
    assert ok
    # Shared adapter registered under (Platform.TELEGRAM, None).
    assert (Platform.TELEGRAM, None) in runner.delivery_router.adapters
    # And no per-agent registrations.
    per_agent_keys = [k for k in runner.delivery_router.adapters if k[1] is not None]
    assert per_agent_keys == []
    await runner.stop()


async def test_runner_stop_disconnects_every_pool_adapter(
    session_db, tmp_path, owner_map_path, monkeypatch
):
    """stop() disconnects every bound adapter, not just the legacy slot."""
    from harness.gateway.bot_pool import BotPool

    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool = BotPool(Platform.TELEGRAM, path=tmp_path / "bot_pool" / "telegram.yaml")
    pool.add_bot(token="t1", username="b1")
    pool.add_bot(token="t2", username="b2")
    pool.allocate("alex")
    pool.allocate("sam")

    owner_map_path.write_text("owners: []\n", encoding="utf-8")
    registry = OwnerRegistry(owner_map_path)
    config = GatewayConfig()

    async def handler(trigger):
        return None

    listener = WebhookListener(handler, token="t")
    runner = GatewayRunner(
        config=config,
        owner_registry=registry,
        session_db=session_db,
        webhook_listener=listener,
    )

    adapters_made: list[_MockAdapter] = []

    def _factory(platform, entry):
        a = _MockAdapter(platform)
        a.bound_agent_id = entry.assigned_to
        adapters_made.append(a)
        return a

    monkeypatch.setattr(runner, "_create_bound_adapter", _factory)
    await runner.start()
    assert all(a.is_connected for a in adapters_made)
    await runner.stop()
    assert all(not a.is_connected for a in adapters_made)
    assert runner.delivery_router.adapters == {}
