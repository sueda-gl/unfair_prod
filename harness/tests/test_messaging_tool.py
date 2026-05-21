"""Tests for ``send_message_to_owner`` — the Phase 3 owner-messaging tool.

Coverage:
- Tool schema looks right (required ``content``, optional
  ``platform`` / ``urgent``, platform enum reflects the live Platform enum).
- Registration: ``register_messaging_tool`` wires the tool into the global
  registry with the right async/toolset/emoji shape; rejects ``None`` deps.
- Default target resolution: agent has a telegram owner → tool sends to
  telegram with the owner's user_id as the chat_id.
- Explicit platform override: ``platform="discord"`` routes to the
  Discord-side owner entry; both adapters never see a wrong-platform
  call.
- Owner-registry miss: no owner registered for the agent → tool returns
  a clear error string (not exception, not unhandled error).
- Platform mismatch: agent has only telegram, asks for discord → tool
  returns a clear "no owner contact configured on discord" error.
- Urgent flag propagates into the delivery metadata.
- Tool dispatches via ``dispatch`` (the async-bridge ``_run_async`` path
  exercised end-to-end).
- ``build_runtime(register_messaging=True, ...)`` wiring: integration
  check that the runtime can dispatch the tool when configured, and
  raises ValueError when the deps are missing.

All gateway adapters are MOCKED — we never hit Telegram or Discord APIs.
The :class:`_RecordingRouter` is a duck-typed substitute for
:class:`DeliveryRouter` that just records the deliver() calls, so tests
assert on the (content, target, metadata) tuple the router would have
sent without spinning up the actual platform-registry machinery.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from harness.gateway import (
    DeliveryRouter,
    DeliveryTarget,
    OwnerRegistry,
    Platform,
)
from harness.tools import (
    SEND_MESSAGE_TO_OWNER_SCHEMA,
    dispatch,
    get_tool_definitions,
    register_messaging_tool,
    registry,
)

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _isolated_registry():
    """Snapshot/restore the global registry between tests so they don't leak."""
    snapshot = list(registry._tools.items())
    registry.clear()
    try:
        yield
    finally:
        registry.clear()
        for name, entry in snapshot:
            registry._tools[name] = entry


def _make_owner_registry(rows: list[dict[str, str]], path: Path) -> OwnerRegistry:
    """Write *rows* to a temp yaml and return the loaded registry."""
    import yaml as _yaml

    path.write_text(_yaml.safe_dump({"owners": rows}), encoding="utf-8")
    return OwnerRegistry(path)


class _RecordingRouter:
    """Duck-typed :class:`DeliveryRouter` substitute that records every call.

    The handler treats the router as duck-typed (only calls ``deliver``),
    so we don't need to subclass the real class. Each call is appended to
    :attr:`calls` and returns a synthetic success envelope shaped like
    the real router's per-target result dict.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        # Per-target return shape — mimics what DeliveryRouter would
        # return on a successful adapter.send.
        self.next_result: dict[str, dict[str, Any]] | None = None

    async def deliver(
        self,
        content: str,
        targets: list[DeliveryTarget],
        metadata: dict[str, Any] | None = None,
        *,
        agent_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        self.calls.append(
            {
                "content": content,
                "targets": list(targets),
                "metadata": dict(metadata) if metadata else None,
                "agent_id": agent_id,
            }
        )
        if self.next_result is not None:
            return self.next_result
        return {
            target.to_string(): {"success": True, "result": "msg-1"}
            for target in targets
        }


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #


def test_schema_required_fields():
    """Only ``content`` is required; ``platform`` and ``urgent`` are optional."""
    params = SEND_MESSAGE_TO_OWNER_SCHEMA["parameters"]
    assert params["required"] == ["content"]

    props = params["properties"]
    assert props["content"]["type"] == "string"
    assert props["platform"]["type"] == "string"
    assert props["urgent"]["type"] == "boolean"
    # Platform enum stays in sync with the Platform enum members.
    assert set(props["platform"]["enum"]) == {p.value for p in Platform}


def test_schema_appears_in_definitions(tmp_path: Path):
    """After registration the schema is exposed via get_tool_definitions."""
    owner_path = tmp_path / "owner_map.yaml"
    owner_path.write_text("owners: []\n", encoding="utf-8")
    owner_registry = OwnerRegistry(owner_path)
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    defs = get_tool_definitions()
    matches = [
        d for d in defs if d["function"]["name"] == "send_message_to_owner"
    ]
    assert len(matches) == 1
    fn = matches[0]["function"]
    assert "content" in fn["parameters"]["properties"]
    assert fn["parameters"]["required"] == ["content"]


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def test_register_messaging_tool_adds_to_registry(tmp_path: Path):
    owner_path = tmp_path / "owner_map.yaml"
    owner_path.write_text("owners: []\n", encoding="utf-8")
    owner_registry = OwnerRegistry(owner_path)
    register_messaging_tool(_RecordingRouter(), owner_registry, "alex")

    entry = registry.get_entry("send_message_to_owner")
    assert entry is not None
    assert entry.toolset == "messaging"
    assert entry.is_async is True
    assert entry.emoji == "📨"


def test_register_messaging_tool_rejects_none_router(tmp_path: Path):
    owner_path = tmp_path / "owner_map.yaml"
    owner_path.write_text("owners: []\n", encoding="utf-8")
    owner_registry = OwnerRegistry(owner_path)
    with pytest.raises(ValueError, match="DeliveryRouter"):
        register_messaging_tool(None, owner_registry, "alex")  # type: ignore[arg-type]


def test_register_messaging_tool_rejects_none_registry():
    with pytest.raises(ValueError, match="OwnerRegistry"):
        register_messaging_tool(
            _RecordingRouter(), None, "alex"  # type: ignore[arg-type]
        )


def test_register_messaging_tool_rejects_empty_agent_id(tmp_path: Path):
    owner_path = tmp_path / "owner_map.yaml"
    owner_path.write_text("owners: []\n", encoding="utf-8")
    owner_registry = OwnerRegistry(owner_path)
    with pytest.raises(ValueError, match="agent_id"):
        register_messaging_tool(_RecordingRouter(), owner_registry, "")


# --------------------------------------------------------------------------- #
# Target resolution
# --------------------------------------------------------------------------- #


def test_default_target_uses_first_owner_entry(tmp_path: Path):
    """No ``platform`` arg → use the first owner the registry returns."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "owner-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch(
        "send_message_to_owner",
        {"content": "hello owner"},
    )
    payload = json.loads(raw)
    assert payload["results"]["telegram:owner-1"]["success"] is True

    assert len(router.calls) == 1
    call = router.calls[0]
    assert call["content"] == "hello owner"
    assert len(call["targets"]) == 1
    target = call["targets"][0]
    assert target.platform == Platform.TELEGRAM
    assert target.chat_id == "owner-1"
    assert target.is_explicit is True
    # ``urgent`` defaults to False; the metadata still carries the flag.
    assert call["metadata"] == {"urgent": False}


def test_explicit_platform_override_to_discord(tmp_path: Path):
    """Agent has telegram + discord; explicit ``platform=discord`` picks discord."""
    owner_registry = _make_owner_registry(
        [
            {"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"},
            {"platform": "discord", "user_id": "dc-1", "agent_id": "alex"},
        ],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch(
        "send_message_to_owner",
        {"content": "via discord", "platform": "discord"},
    )
    payload = json.loads(raw)
    assert "results" in payload

    assert len(router.calls) == 1
    target = router.calls[0]["targets"][0]
    assert target.platform == Platform.DISCORD
    assert target.chat_id == "dc-1"


def test_owner_registry_miss_returns_clean_error(tmp_path: Path):
    """No owner row at all for the agent → clean error string, not exception."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "owner-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "sam")  # sam has no owner

    raw = dispatch("send_message_to_owner", {"content": "anybody home?"})
    payload = json.loads(raw)
    assert "error" in payload
    assert "no owner registered" in payload["error"].lower()
    assert "sam" in payload["error"]
    # And nothing was sent.
    assert router.calls == []


def test_platform_mismatch_returns_clean_error(tmp_path: Path):
    """Agent has only telegram but asks for discord → clean platform-specific error."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch(
        "send_message_to_owner",
        {"content": "via discord", "platform": "discord"},
    )
    payload = json.loads(raw)
    assert "error" in payload
    err = payload["error"].lower()
    assert "discord" in err
    assert "alex" in err
    assert "no owner contact configured" in err
    # And nothing was sent.
    assert router.calls == []


def test_unknown_platform_returns_clean_error(tmp_path: Path):
    """``platform="signal"`` → clean error listing supported platforms."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch(
        "send_message_to_owner",
        {"content": "hi", "platform": "signal"},
    )
    payload = json.loads(raw)
    assert "error" in payload
    assert "signal" in payload["error"]
    assert "telegram" in payload["error"]  # supported list mentions actual options
    assert router.calls == []


# --------------------------------------------------------------------------- #
# Argument validation
# --------------------------------------------------------------------------- #


def test_missing_content_returns_error(tmp_path: Path):
    """``content`` is required — missing → clean error, no router call."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch("send_message_to_owner", {})
    payload = json.loads(raw)
    assert "error" in payload
    assert "content" in payload["error"].lower()
    assert router.calls == []


def test_empty_content_returns_error(tmp_path: Path):
    """Empty-string ``content`` also fails the required check."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch("send_message_to_owner", {"content": ""})
    payload = json.loads(raw)
    assert "error" in payload
    assert router.calls == []


def test_non_string_platform_returns_error(tmp_path: Path):
    """A non-string ``platform`` value (LLM mistake) is rejected cleanly."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    # Pass an integer via the registry entry directly so dispatch's
    # coerce_tool_args doesn't try to repair it (the schema declares
    # platform as string, so coerce_tool_args wouldn't convert an int).
    raw = dispatch("send_message_to_owner", {"content": "hi", "platform": 42})
    payload = json.loads(raw)
    assert "error" in payload
    assert "platform" in payload["error"].lower()
    assert router.calls == []


# --------------------------------------------------------------------------- #
# Urgent flag
# --------------------------------------------------------------------------- #


def test_urgent_true_propagates_to_metadata(tmp_path: Path):
    """``urgent=True`` lands in the delivery metadata."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    dispatch(
        "send_message_to_owner",
        {"content": "urgent!", "urgent": True},
    )
    assert router.calls[0]["metadata"] == {"urgent": True}


def test_urgent_string_true_coerced_via_dispatch(tmp_path: Path):
    """``urgent="true"`` is coerced by the dispatch layer before the handler."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    dispatch(
        "send_message_to_owner",
        {"content": "urgent!", "urgent": "true"},
    )
    # coerce_tool_args (dispatch.py:422-432) flips "true" → True.
    assert router.calls[0]["metadata"] == {"urgent": True}


def test_urgent_default_false(tmp_path: Path):
    """Omitting urgent → metadata still carries the flag set to False."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    dispatch("send_message_to_owner", {"content": "regular"})
    assert router.calls[0]["metadata"] == {"urgent": False}


# --------------------------------------------------------------------------- #
# Dispatch — the async _run_async bridge end-to-end
# --------------------------------------------------------------------------- #


def test_dispatch_routes_through_async_bridge(tmp_path: Path):
    """The handler is async; dispatch must route through ``_run_async``.

    This is structurally identical to ``test_dispatch_async_handler_via_bridge``
    in test_tools.py, but uses the real messaging tool's registration
    pathway. If the dispatch layer's async bridge ever regresses, this
    test fails before any real platform send is attempted.
    """
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch("send_message_to_owner", {"content": "hello"})
    # If the async bridge failed, raw would be a {"error": "..."} JSON
    # mentioning the handler exception. Asserting on the success shape
    # is enough — the handler reached the router and returned a normal
    # result.
    payload = json.loads(raw)
    assert "results" in payload
    assert "error" not in payload


def test_dispatch_propagates_router_failure_envelope(tmp_path: Path):
    """A failed router result lands in the tool output without raising."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    router.next_result = {
        "telegram:tg-1": {"success": False, "error": "telegram unreachable"},
    }
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch("send_message_to_owner", {"content": "hi"})
    payload = json.loads(raw)
    # The handler returns the router's envelope intact — it's the
    # router's job to model per-target success / error, not the tool's.
    assert payload["results"]["telegram:tg-1"]["success"] is False
    assert "telegram unreachable" in payload["results"]["telegram:tg-1"]["error"]


# --------------------------------------------------------------------------- #
# Multi-agent isolation via re-registration
# --------------------------------------------------------------------------- #


def test_re_registration_swaps_agent_id_and_deps(tmp_path: Path):
    """Calling register_messaging_tool again for a different agent rebinds it."""
    owner_registry = _make_owner_registry(
        [
            {"platform": "telegram", "user_id": "tg-alex", "agent_id": "alex"},
            {"platform": "discord", "user_id": "dc-sam", "agent_id": "sam"},
        ],
        tmp_path / "owner_map.yaml",
    )
    router_alex = _RecordingRouter()
    router_sam = _RecordingRouter()

    register_messaging_tool(router_alex, owner_registry, "alex")
    dispatch("send_message_to_owner", {"content": "for alex"})
    assert router_alex.calls[0]["targets"][0].chat_id == "tg-alex"

    # Now re-register for sam — the registry overwrites with an INFO log;
    # subsequent dispatches go to sam's router with sam's owner.
    register_messaging_tool(router_sam, owner_registry, "sam")
    dispatch("send_message_to_owner", {"content": "for sam"})
    assert router_sam.calls[0]["targets"][0].chat_id == "dc-sam"
    # alex's router didn't pick up sam's call.
    assert len(router_alex.calls) == 1


# --------------------------------------------------------------------------- #
# OwnerRegistry.lookup_owner_for_agent (the new helper)
# --------------------------------------------------------------------------- #


def test_lookup_owner_for_agent_returns_first_match(tmp_path: Path):
    owner_registry = _make_owner_registry(
        [
            {"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"},
            {"platform": "discord", "user_id": "dc-1", "agent_id": "alex"},
        ],
        tmp_path / "owner_map.yaml",
    )
    entry = owner_registry.lookup_owner_for_agent("alex")
    assert entry is not None
    assert entry.platform == Platform.TELEGRAM  # first row wins
    assert entry.user_id == "tg-1"


def test_lookup_owner_for_agent_filters_by_platform(tmp_path: Path):
    owner_registry = _make_owner_registry(
        [
            {"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"},
            {"platform": "discord", "user_id": "dc-1", "agent_id": "alex"},
        ],
        tmp_path / "owner_map.yaml",
    )
    entry = owner_registry.lookup_owner_for_agent(
        "alex", platform=Platform.DISCORD
    )
    assert entry is not None
    assert entry.platform == Platform.DISCORD
    assert entry.user_id == "dc-1"


def test_lookup_owner_for_agent_returns_none_when_missing(tmp_path: Path):
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    assert owner_registry.lookup_owner_for_agent("sam") is None
    # Right agent but wrong platform → still None.
    assert (
        owner_registry.lookup_owner_for_agent("alex", platform=Platform.DISCORD)
        is None
    )


# --------------------------------------------------------------------------- #
# build_runtime integration (the `register_messaging` flag)
# --------------------------------------------------------------------------- #


def test_build_runtime_register_messaging_requires_deps(tmp_path: Path, monkeypatch):
    """``register_messaging=True`` without router + registry raises ValueError."""
    from harness.agent import build_runtime

    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")

    with pytest.raises(ValueError, match="delivery_router"):
        build_runtime(
            "alex",
            register_http=False,
            register_messaging=True,
        )


def test_build_runtime_register_messaging_wires_tool(tmp_path: Path, monkeypatch):
    """``register_messaging=True`` with deps wires the tool so dispatch works."""
    from harness.agent import build_runtime

    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")

    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()

    runtime = build_runtime(
        "alex",
        register_http=False,
        register_messaging=True,
        delivery_router=router,  # type: ignore[arg-type]  # duck-typed
        owner_registry=owner_registry,
    )
    assert runtime is not None

    # The tool is registered; dispatch through the live registry.
    raw = dispatch("send_message_to_owner", {"content": "from build_runtime"})
    payload = json.loads(raw)
    assert "results" in payload
    assert router.calls[0]["content"] == "from build_runtime"


def test_build_runtime_register_messaging_default_off(tmp_path: Path, monkeypatch):
    """When ``register_messaging`` is not set, the tool is NOT in the registry."""
    from harness.agent import build_runtime

    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")

    runtime = build_runtime("alex", register_http=False)
    assert runtime is not None
    # The messaging tool didn't get registered.
    assert "send_message_to_owner" not in registry.list_tools()


# --------------------------------------------------------------------------- #
# Non-dict args defensive path
# --------------------------------------------------------------------------- #


def test_handler_rejects_non_dict_args(tmp_path: Path):
    """The handler defends against direct (non-dispatch) invocation with garbage args."""
    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    router = _RecordingRouter()
    register_messaging_tool(router, owner_registry, "alex")

    entry = registry.get_entry("send_message_to_owner")
    # Bypass dispatch's coerce_tool_args (which only operates on dicts):
    # call the handler directly with a non-dict value to exercise the
    # guard. The handler is async, so we drive it through the same
    # _run_async bridge dispatch uses.
    from harness.tools.dispatch import _run_async

    raw = _run_async(entry.handler("not a dict"))  # type: ignore[arg-type]
    payload = json.loads(raw)
    assert "error" in payload
    assert router.calls == []


# --------------------------------------------------------------------------- #
# Real DeliveryRouter — light integration via a mocked adapter
# --------------------------------------------------------------------------- #


def test_with_real_delivery_router_and_mock_adapter(tmp_path: Path):
    """End-to-end through a real DeliveryRouter wired to a mock adapter.

    Verifies the (target.chat_id, content, metadata) tuple the adapter
    receives matches what the tool intended — the duck-typed
    _RecordingRouter is fine for unit coverage but doesn't exercise the
    real router's target resolution. This test bridges that gap.
    """
    from harness.gateway.platforms.base import BasePlatformAdapter, SendResult

    class _MockAdapter(BasePlatformAdapter):
        MAX_MESSAGE_LENGTH = 4000

        def __init__(self, platform: Platform) -> None:
            super().__init__(platform)
            self.sent: list[dict[str, Any]] = []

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

    adapter = _MockAdapter(Platform.TELEGRAM)
    router = DeliveryRouter({Platform.TELEGRAM: adapter})

    owner_registry = _make_owner_registry(
        [{"platform": "telegram", "user_id": "tg-1", "agent_id": "alex"}],
        tmp_path / "owner_map.yaml",
    )
    register_messaging_tool(router, owner_registry, "alex")

    raw = dispatch(
        "send_message_to_owner",
        {"content": "real router", "urgent": True},
    )
    payload = json.loads(raw)
    assert payload["results"]["telegram:tg-1"]["success"] is True

    # The adapter saw the right chat_id + the urgent metadata.
    assert len(adapter.sent) == 1
    assert adapter.sent[0]["chat_id"] == "tg-1"
    assert adapter.sent[0]["content"] == "real router"
    assert adapter.sent[0]["metadata"] == {"urgent": True}
