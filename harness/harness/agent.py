# Tier 4 (greenfield).
# Hermes' ``run_agent.AIAgent`` constructor is ~700 lines because it owns
# credential resolution, profile setup, plugin discovery, MCP registration,
# adapter selection, prompt-cache restoration, signal handling, etc. The
# harness' wiring is tiny: instantiate the subsystems, register the memory
# tool, return an :class:`AgentRuntime`. Each subsystem already does its own
# initialization in its constructor, so this module is just composition.
"""Top-level wiring — ``build_runtime(agent_id)`` returns a ready-to-use
:class:`harness.loop.AgentRuntime`.

The shape of this function deliberately mirrors the manual setup
documented in :mod:`harness.tools` — construct the per-agent
MemoryStore + BuiltinMemoryProvider + MemoryManager, the
PromptBuilder, the LLMClient, the SkillRegistry, the SessionDB,
register the memory tool against the provider, and pass everything to
the :class:`AgentRuntime` constructor.

Two callable shapes:

  - :func:`build_runtime(agent_id, config=None, session_db=None,
                          skill_registry=None)` — full wiring.
    Defaults to constructing each subsystem from ``Config.from_env()``
    and a per-agent SessionDB / SkillRegistry. Tests pass overrides.
  - :func:`build_default_config()` — small helper for tests that need
    a real Config under a temp TILEGAME_HOME without doing the
    monkeypatching themselves.
"""

from __future__ import annotations

import logging

from harness.config import Config
from harness.gateway.delivery import DeliveryRouter
from harness.gateway.owner_registry import OwnerRegistry
from harness.llm.client import LLMClient
from harness.loop.game_tokens import GameTokenStore
from harness.loop.runtime import AgentRuntime
from harness.loop.scheduled_wake import ScheduledWakeStore
from harness.memory.builtin_provider import BuiltinMemoryProvider
from harness.memory.manager import MemoryManager
from harness.memory.store import MemoryStore
from harness.prompt.builder import PromptBuilder
from harness.skills.registry import SkillRegistry
from harness.state.session import SessionDB
from harness.tools.http_tool import register_http_tool
from harness.tools.memory_tool import register_memory_tool
from harness.tools.messaging_tool import register_messaging_tool
from harness.tools.schedule_tool import register_schedule_tool

logger = logging.getLogger(__name__)


def build_runtime(
    agent_id: str,
    *,
    config: Config | None = None,
    session_db: SessionDB | None = None,
    skill_registry: SkillRegistry | None = None,
    llm_client: LLMClient | None = None,
    register_http: bool = True,
    register_messaging: bool = False,
    delivery_router: DeliveryRouter | None = None,
    owner_registry: OwnerRegistry | None = None,
    register_schedule: bool = False,
    scheduled_wake_store: ScheduledWakeStore | None = None,
    game_token_store: GameTokenStore | None = None,
) -> AgentRuntime:
    """Construct an :class:`AgentRuntime` plus all its bound dependencies.

    Args:
        agent_id: The agent identifier (one per agent).
        config: Pre-loaded ``Config``; defaults to ``Config.from_env()``.
        session_db: Pre-opened ``SessionDB``; defaults to a fresh
            instance at the default DB path under ``TILEGAME_HOME``.
        skill_registry: Pre-built ``SkillRegistry``; defaults to a fresh
            empty instance — load skills before/after this call.
        llm_client: Pre-built ``LLMClient``; defaults to a fresh
            instance bound to ``config``.
        register_http: When True (default), register the ``http_call``
            tool against ``config.allowed_hosts``. Tests usually disable
            this so the only tool the runtime sees is the test stub.
        register_messaging: When True, register the
            ``send_message_to_owner`` tool. Requires both
            ``delivery_router`` and ``owner_registry`` — these come from
            the gateway-builder's :class:`harness.gateway.GatewayRunner`.
            Defaults to False because tests and the CLI smoke run don't
            need the gateway-backed tool wired in.
        delivery_router: The gateway's :class:`DeliveryRouter`. Required
            when ``register_messaging`` is True.
        owner_registry: The gateway's :class:`OwnerRegistry`. Required
            when ``register_messaging`` is True.
        register_schedule: When True, register the agent-self-scheduling
            tool trio (``schedule_wake``, ``list_scheduled_wakes``,
            ``cancel_scheduled_wake``). Requires ``scheduled_wake_store``.
        scheduled_wake_store: The process-wide
            :class:`ScheduledWakeStore`. Required when
            ``register_schedule`` is True.
        game_token_store: The process-wide :class:`GameTokenStore`.
            When set AND ``register_http`` is True, the registered
            ``http_call`` handler auto-attaches the agent's Bearer
            token (per Layer 2 contract §9) to outbound calls whose
            URL origin matches ``config.game_base_url``. When None
            (default), no auth header is injected and the existing
            one-arg call shape continues to work.

    Returns:
        The :class:`AgentRuntime`.

    Side effects: registers the ``memory`` (and optionally ``http_call``
    + ``send_message_to_owner``) tools against the process-wide tool
    registry. Multiple ``build_runtime`` calls in the same process
    replace each other's per-agent tool bindings.
    """
    if not agent_id:
        raise ValueError("agent_id is required")
    config = config or Config.from_env()

    # Memory: per-agent store + provider, registered with the manager
    # (one external slot reserved per the manager's contract; v1 we only
    # add the builtin).
    memory_store = MemoryStore(agent_id=agent_id)
    memory_store.load_from_disk()
    memory_provider = BuiltinMemoryProvider(memory_store)
    memory_manager = MemoryManager()
    memory_manager.add_provider(memory_provider)
    register_memory_tool(memory_provider)

    # HTTP tool — gated by allowed_hosts; off by default in tests so the
    # stub tool is the only one visible. When ``game_token_store`` is
    # provided the wrapper also auto-attaches the agent's Bearer token to
    # outbound calls whose URL origin matches ``config.game_base_url``
    # (Layer 2 contract §9). When unset, injection is disabled so the
    # one-arg ``register_http_tool(config)`` shape used by tests still
    # works.
    if register_http:
        register_http_tool(
            config,
            agent_id=agent_id if game_token_store is not None else None,
            game_token_store=game_token_store,
        )

    # Messaging tool — only wired when the caller has a gateway running.
    # The gateway-builder owns the DeliveryRouter + OwnerRegistry; this
    # call binds them per-agent through a closure (same pattern as the
    # memory + http tools).
    if register_messaging:
        if delivery_router is None or owner_registry is None:
            raise ValueError(
                "register_messaging=True requires both delivery_router "
                "and owner_registry; they come from the gateway runner"
            )
        register_messaging_tool(delivery_router, owner_registry, agent_id)

    # Schedule tool — only wired when the caller has a ScheduledWakeStore.
    # The store is process-wide (shared SessionDB connection) and is owned
    # by the gateway boot path; tests pass an explicit one.
    if register_schedule:
        if scheduled_wake_store is None:
            raise ValueError(
                "register_schedule=True requires a scheduled_wake_store"
            )
        register_schedule_tool(scheduled_wake_store, agent_id)

    # Per-process resources.
    session_db = session_db or SessionDB()
    skill_registry = skill_registry or SkillRegistry()
    llm_client = llm_client or LLMClient(config)
    prompt_builder = PromptBuilder(
        agent_id=agent_id,
        memory_store=memory_store,
    )

    return AgentRuntime(
        agent_id=agent_id,
        config=config,
        llm_client=llm_client,
        memory_manager=memory_manager,
        memory_store=memory_store,
        prompt_builder=prompt_builder,
        session_db=session_db,
        skill_registry=skill_registry,
    )


__all__ = ["build_runtime"]
