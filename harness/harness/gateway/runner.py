# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/run.py
# Modifications:
#   - Hermes' gateway/run.py is 17,385 lines because GatewayRunner owns
#     pairing UI, multi-platform mirror, restart watchdog, shutdown forensics,
#     supply-chain advisories, systemd integration, kanban notifier, slash-
#     confirm UI, model picker, queued events, prefill messages, ephemeral
#     system prompts, reasoning config, provider routing, fallback model
#     rotation, busy-input modes, draining lifecycle, mid-stream restart,
#     service-tier headers, tirith security scanner, voice mode, auto-TTS,
#     channel directory, display config, status writes, runtime footer,
#     stream consumer, session memo monitor, plus a thousand other things.
#   - The harness runner is < 350 lines: lifecycle (start / stop), per-
#     platform adapter construction, agent-cache LRU (capped at 128, mirrors
#     gateway/run.py:1275-1276), incoming-message routing via the owner
#     registry, and webhook injection via the loop-builder's WebhookListener.
#   - Adapter creation pattern preserved from gateway/run.py:5478 — small
#     hardcoded mapping. We don't ship the platform_registry plugin
#     discovery (overkill for two platforms).
#   - Agent cache pattern preserved from gateway/run.py:1264-1276 — an
#     OrderedDict capped at 128 entries with move_to_end on hit and
#     popitem(last=False) on eviction. Same prefix-cache rationale.
#   - _handle_message routing pattern preserved in spirit from
#     gateway/run.py:5999 — resolve session, look up the agent for this
#     source, call inject_owner_message in-process (no HTTP).
"""GatewayRunner — orchestrator for the messaging gateway.

One :class:`GatewayRunner` per process. Construct with a
:class:`GatewayConfig`, :class:`OwnerRegistry`, a shared
:class:`SessionDB`, and a :class:`WebhookListener` (the runtime's
in-process injection point). Call :meth:`start` to spin up every
configured platform; :meth:`stop` to tear down.

Per-message flow (mirrors hermes-agent/gateway/run.py:5999-6800 in
spirit, condensed to ~30 lines):

  1. Adapter receives a message, builds a :class:`MessageEvent` with
     a :class:`SessionSource` whose ``agent_id`` came from the
     adapter's ``resolve_agent`` callback.
  2. Adapter calls its registered handler →
     :meth:`GatewayRunner._handle_inbound`.
  3. Handler resolves / opens a session via :class:`SessionStore`,
     then calls
     ``WebhookListener.inject_owner_message(agent_id, content, source)``.
  4. The runtime processes the trigger, then calls back through the
     :class:`DeliveryRouter` to send the agent's reply.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any

from harness.gateway.bot_pool import BotEntry, BotPool
from harness.gateway.config import GatewayConfig, Platform
from harness.gateway.delivery import DeliveryRouter, DeliveryTarget
from harness.gateway.owner_registry import OwnerRegistry
from harness.gateway.platforms.base import BasePlatformAdapter, MessageEvent
from harness.gateway.platforms.discord import DiscordAdapter
from harness.gateway.platforms.telegram import TelegramAdapter
from harness.gateway.platforms.whatsapp import (
    WhatsAppAccountConfig,
    WhatsAppAdapter,
    WhatsAppBridgeManager,
)
from harness.gateway.session import SessionStore, build_session_key
from harness.gateway.whatsapp_pool import WhatsAppAccountPool
from harness.loop.webhook import WebhookListener
from harness.state.db import get_tilegame_home
from harness.state.session import SessionDB

logger = logging.getLogger(__name__)

# Pattern from hermes-agent/gateway/run.py:1264-1276. The runtime cache
# matters for prompt caching (every new AgentRuntime instance would
# rebuild the system prompt, breaking prefix cache on Anthropic /
# OpenAI). 128 is generous for a v1 multi-agent process — most homes
# have 1-2 agents.
_AGENT_CACHE_MAX = 128


class GatewayRunner:
    """Process-wide orchestrator for inbound + outbound messaging.

    Holds:
      * One adapter per configured platform.
      * A shared :class:`DeliveryRouter` for outbound sends.
      * A shared :class:`SessionStore` (thin facade over the harness
        :class:`SessionDB`).
      * An LRU cache of per-agent runtimes (avoids rebuilding the
        system prompt every turn).
      * A reference to the :class:`WebhookListener` so inbound owner
        messages can be injected in-process without HTTP.

    Construction is dependency-injected: tests can swap the registry,
    the SessionDB, or the runtime-factory without monkey-patching.
    """

    def __init__(
        self,
        config: GatewayConfig,
        owner_registry: OwnerRegistry,
        session_db: SessionDB,
        webhook_listener: WebhookListener,
        runtime_factory: Any | None = None,
        delivery_router: DeliveryRouter | None = None,
    ):
        self.config = config
        self.owner_registry = owner_registry
        self.session_db = session_db
        self.webhook_listener = webhook_listener
        # Default factory is `harness.agent.build_runtime`. Tests inject
        # a no-op factory to avoid spinning up real LLM clients.
        self._runtime_factory = runtime_factory
        self.session_store = SessionStore(session_db)
        self.delivery_router = delivery_router or DeliveryRouter()
        self.adapters: dict[Platform, BasePlatformAdapter] = {}
        # Pattern from hermes-agent/gateway/run.py:1275-1276.
        self._agent_cache: OrderedDict[str, Any] = OrderedDict()
        self._agent_cache_lock = asyncio.Lock()
        self._running = False
        # WhatsApp bridge manager — single shared Node process for all
        # WhatsApp accounts. Lazily created when WhatsApp accounts exist
        # at start() time. None when WhatsApp isn't configured.
        self._whatsapp_bridge: WhatsAppBridgeManager | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> bool:
        """Construct + connect every configured adapter. Returns True on full success.

        Per-user bot pool mode: for each platform with a populated pool
        at ``<TILEGAME_HOME>/bot_pool/<platform>.yaml``, spin up one
        adapter per assigned entry — each bound to its agent. The
        :class:`DeliveryRouter` is keyed by ``(platform, agent_id)`` so
        outbound sends route via the right bot.

        Legacy shared mode: when a platform has no pool file (or an
        empty pool) AND :attr:`GatewayConfig.<platform>_bot_token` is
        set, a single shared adapter handles the platform — matches the
        pre-pool behavior so existing deployments don't regress.

        Mirrors hermes-agent/gateway/run.py:3297 in spirit (iterate
        platforms, construct adapters, call connect). Partial failure
        (Discord OK, Telegram down) is non-fatal — the runner stays up
        serving the platforms that connected.
        """
        if self._running:
            logger.warning("gateway runner already running")
            return True

        connected: list[tuple[Platform, str | None]] = []
        for platform in Platform:
            # WhatsApp is wired separately — it lives behind a shared
            # multi-account Node bridge, not a per-token bot pool.
            if platform == Platform.WHATSAPP:
                continue
            pool = self._load_pool_if_present(platform)
            assigned_entries: list[BotEntry] = (
                pool.list_assigned() if pool is not None else []
            )
            if assigned_entries:
                for entry in assigned_entries:
                    adapter = self._create_bound_adapter(platform, entry)
                    if adapter is None:
                        continue
                    if not await self._connect_and_register(
                        platform, adapter, agent_id=entry.assigned_to
                    ):
                        continue
                    connected.append((platform, entry.assigned_to))
                continue

            # Legacy shared mode — no pool entry; fall back to the env token.
            if not self.config.token_for(platform):
                continue
            adapter = self._create_adapter(platform)
            if adapter is None:
                continue
            if not await self._connect_and_register(platform, adapter, agent_id=None):
                continue
            connected.append((platform, None))

        # WhatsApp — one shared Node bridge, N Python adapters. Per role
        # spec: if the bridge fails to start the gateway continues
        # running with Telegram/Discord only.
        whatsapp_connected = await self._start_whatsapp()
        connected.extend(whatsapp_connected)

        if not connected:
            logger.warning(
                "no platforms configured (set TELEGRAM_BOT_TOKEN and/or "
                "DISCORD_BOT_TOKEN, populate the bot_pool YAML, or pair a "
                "WhatsApp account via scripts/pair_whatsapp.py)"
            )
        self._running = True
        logger.info(
            "gateway connected adapters: %s",
            [(p.value, aid) for p, aid in connected],
        )
        return True

    async def _start_whatsapp(self) -> list[tuple[Platform, str | None]]:
        """Start the shared WhatsApp bridge and connect one adapter per agent.

        Returns the list of (Platform.WHATSAPP, agent_id) tuples that
        connected successfully. Empty list = WhatsApp wasn't configured
        OR the bridge couldn't start.

        Failure modes that are logged + skipped (NOT fatal to the gateway):
          * Whatsapp pool yaml missing or empty
          * No paired AND assigned entries
          * Node not on PATH
          * Bridge fails to spawn (port conflict, node_modules missing)
          * Bridge spawns but no account reaches "connected" in 30s
        """
        pool_path = get_tilegame_home() / "bot_pool" / "whatsapp.yaml"
        if not pool_path.exists():
            return []
        wa_pool = WhatsAppAccountPool(path=pool_path)
        paired = [
            acc for acc in wa_pool.list_paired() if acc.assigned_to
        ]
        if not paired:
            return []

        manager = WhatsAppBridgeManager(
            bridge_dir=self.config.whatsapp_bridge_dir,
            port=self.config.whatsapp_bridge_port,
            reply_prefix=self.config.whatsapp_reply_prefix,
        )
        bridge_accounts = [
            WhatsAppAccountConfig(
                account_id=acc.account_id, session_dir=acc.session_dir
            )
            for acc in paired
        ]
        ok = await manager.start(bridge_accounts)
        if not ok:
            logger.warning(
                "whatsapp bridge failed to start; skipping WhatsApp adapters "
                "(Telegram/Discord remain unaffected)"
            )
            return []
        self._whatsapp_bridge = manager

        connected: list[tuple[Platform, str | None]] = []
        for acc in paired:
            adapter = WhatsAppAdapter(
                account_id=acc.account_id,
                bridge_url=manager.bridge_url,
                bound_agent_id=acc.assigned_to,
                allowed_owners=self._whatsapp_allowed_owners_for_agent(
                    acc.assigned_to
                ),
            )
            if not await self._connect_and_register(
                Platform.WHATSAPP, adapter, agent_id=acc.assigned_to
            ):
                continue
            connected.append((Platform.WHATSAPP, acc.assigned_to))
        return connected

    def _whatsapp_allowed_owners_for_agent(self, agent_id: str) -> list[str]:
        """Pull the WhatsApp DM allowlist for ``agent_id`` from the owner registry.

        For WhatsApp, owner_map.yaml rows with platform=whatsapp carry the
        owner's phone number as ``user_id``. We accept either the raw
        phone digits or the full ``<digits>@s.whatsapp.net`` form. The
        adapter's _should_process_message normalizes inbound sender ids
        the same way before checking.
        """
        owners = [
            entry for entry in self.owner_registry.list_owners()
            if entry.platform == Platform.WHATSAPP and entry.agent_id == agent_id
        ]
        return [entry.user_id for entry in owners]

    async def _connect_and_register(
        self,
        platform: Platform,
        adapter: BasePlatformAdapter,
        *,
        agent_id: str | None,
    ) -> bool:
        """Wire the handler + resolver, ``connect``, and register with the router.

        Returns False on connect failure so the caller can skip it.
        """
        adapter.set_message_handler(self._handle_inbound)
        adapter.resolve_agent = lambda uid, p=platform: self._resolve_agent(p, uid)
        ok = await adapter.connect()
        if not ok:
            logger.warning(
                "[%s%s] adapter failed to connect; skipping",
                platform.value, f":{agent_id}" if agent_id else "",
            )
            return False
        # Keep self.adapters legacy-shaped (Platform → first adapter)
        # so existing callers like the auto-reply path can still read
        # back. Per-agent keying lives in delivery_router.adapters.
        self.adapters.setdefault(platform, adapter)
        self.delivery_router.register_adapter(platform, adapter, agent_id=agent_id)
        return True

    def _load_pool_if_present(self, platform: Platform) -> BotPool | None:
        """Construct a :class:`BotPool` only if the yaml file exists on disk.

        We don't auto-create here — the constructor would create an
        empty file as a side effect, which would mask the "no pool
        configured" legacy path. Path resolution mirrors
        :class:`BotPool` (``<TILEGAME_HOME>/bot_pool/<platform>.yaml``).
        """
        pool_path = get_tilegame_home() / "bot_pool" / f"{platform.value}.yaml"
        if not pool_path.exists():
            return None
        return BotPool(platform, path=pool_path)

    async def stop(self) -> None:
        """Disconnect every adapter, then stop the WhatsApp bridge. Idempotent."""
        if not self._running:
            return
        # Iterate over the router's full (platform, agent_id) keying so
        # per-bot adapters are all stopped — not just the legacy
        # self.adapters[platform] entries.
        router_entries = list(self.delivery_router.adapters.items())
        seen: set[int] = set()
        for (platform, agent_id), adapter in router_entries:
            if id(adapter) in seen:
                continue
            seen.add(id(adapter))
            try:
                await adapter.disconnect()
            except Exception:
                logger.exception(
                    "[%s%s] disconnect raised",
                    platform.value, f":{agent_id}" if agent_id else "",
                )
            self.delivery_router.unregister_adapter(platform, agent_id=agent_id)
        self.adapters.clear()
        # Tear down the WhatsApp bridge AFTER all adapters are
        # disconnected — they share it; ripping the bridge out from
        # under a live adapter would log spurious errors.
        if self._whatsapp_bridge is not None:
            try:
                await self._whatsapp_bridge.stop()
            except Exception:
                logger.exception("whatsapp bridge stop raised")
            self._whatsapp_bridge = None
        self._running = False

    # ------------------------------------------------------------------ #
    # Adapter construction
    # ------------------------------------------------------------------ #

    def _create_adapter(self, platform: Platform) -> BasePlatformAdapter | None:
        """Construct the shared adapter for ``platform``. Returns None on missing token.

        Pattern from hermes-agent/gateway/run.py:5478 (_create_adapter)
        but with a hardcoded mapping instead of the platform_registry
        — we have two platforms, not twenty.
        """
        token = self.config.token_for(platform)
        if not token:
            return None
        if platform == Platform.TELEGRAM:
            return TelegramAdapter(
                token=token,
                allowed_owners=self.config.allowed_owners(platform),
            )
        if platform == Platform.DISCORD:
            return DiscordAdapter(
                token=token,
                allowed_owners=self.config.allowed_owners(platform),
            )
        logger.warning("no factory for platform %s", platform.value)
        return None

    def _create_bound_adapter(
        self, platform: Platform, entry: BotEntry
    ) -> BasePlatformAdapter | None:
        """Construct an adapter bound to ``entry.assigned_to``.

        Each pool entry has its own token; the adapter serves only the
        bound agent (inbound events skip the owner_registry lookup).
        Allowlist is still pulled from :class:`GatewayConfig` so an
        operator can keep per-platform allowlists in env.
        """
        agent_id = entry.assigned_to
        if not agent_id:
            return None
        allowed = self.config.allowed_owners(platform)
        if platform == Platform.TELEGRAM:
            return TelegramAdapter(
                token=entry.token,
                allowed_owners=allowed,
                bound_agent_id=agent_id,
            )
        if platform == Platform.DISCORD:
            return DiscordAdapter(
                token=entry.token,
                allowed_owners=allowed,
                bound_agent_id=agent_id,
            )
        logger.warning("no factory for platform %s", platform.value)
        return None

    # ------------------------------------------------------------------ #
    # Inbound routing
    # ------------------------------------------------------------------ #

    def _resolve_agent(self, platform: Platform, user_id: str) -> str | None:
        """Look up the owner_registry. Adapters call this before building events."""
        return self.owner_registry.lookup_agent(platform, user_id)

    async def _handle_inbound(self, event: MessageEvent) -> Any:
        """Route an inbound message into the runtime.

        Pattern from hermes-agent/gateway/run.py:5999 in spirit. We
        skip Hermes' interrupt/queue/busy-session/draining machinery
        because v1 owner-message turns are short and serial.

        Steps:
          1. Confirm the source carries an agent_id (adapter already
             dropped non-mapped senders, but defensive check).
          2. Open / reuse the gateway session (so the owner's reply
             messages share a row in the sessions table).
          3. Build the source_metadata dict for the runtime — it uses
             this to construct the session key on its side (matches
             the format build_session_key uses on ours).
          4. Call WebhookListener.inject_owner_message in-process.
        """
        source = event.source
        if not source.agent_id:
            logger.debug("inbound event has no agent_id; dropping")
            return None

        # Open the session if it doesn't exist. The runtime's
        # ``_open_session`` will look up by the same key and reuse it.
        try:
            self.session_store.find_or_create(source)
        except Exception:
            logger.exception("session open failed for agent=%s", source.agent_id)
            # Continue — the runtime will create its own session row if ours fails.

        source_metadata = {
            "platform": source.platform.value,
            "chat_id": source.chat_id,
            "user_id": source.user_id,
            "chat_type": source.chat_type,
            "thread_id": source.thread_id,
            "message_id": source.message_id,
        }
        # Prune Nones so the runtime's session-key builder gets a clean
        # source block.
        source_metadata = {k: v for k, v in source_metadata.items() if v is not None}

        # Cache warm-up (the runtime instance creation is the expensive
        # piece — prompt builder, memory manager, etc.). For v1 we just
        # touch the cache so the LRU stays honest; the actual runtime is
        # built/used by the WebhookListener via the trigger handler.
        await self._touch_agent_cache(source.agent_id)

        summary = await self.webhook_listener.inject_owner_message(
            source.agent_id,
            event.text,
            source_metadata=source_metadata,
        )

        # Auto-reply: when the turn ended with a plain assistant text,
        # echo it back over the same platform/chat the message arrived
        # on. This is the universally-expected chat-bot UX — owner sends
        # text, agent replies with text. If the agent explicitly chose
        # to use send_message_to_owner instead (or no text response),
        # we skip silently.
        await self._auto_reply(summary, source)
        return summary

    async def _auto_reply(self, summary: Any, source: Any) -> None:
        """Deliver the assistant's final text back over the inbound channel."""
        if not isinstance(summary, dict):
            return
        if summary.get("exit_reason") != "text_response":
            return
        session_id = summary.get("session_id")
        if not session_id:
            return
        # Skip the auto-reply when the agent already delivered via the
        # send_message_to_owner tool earlier in the same turn — otherwise
        # the owner gets the same content twice (tool send + auto-reply).
        if self._messaging_tool_fired_in_turn(session_id):
            return
        text = self._fetch_last_assistant_text(session_id)
        if not text:
            return
        target = DeliveryTarget(
            platform=source.platform,
            chat_id=source.chat_id,
            thread_id=source.thread_id,
            is_origin=True,
        )
        try:
            await self.delivery_router.deliver(
                text, [target], agent_id=source.agent_id
            )
        except Exception:
            logger.exception(
                "auto-reply delivery failed for agent=%s", source.agent_id
            )

    def _fetch_last_assistant_text(self, session_id: str) -> str | None:
        """Return the last assistant message's content for ``session_id``."""
        msgs = self.session_db.get_messages(session_id=session_id)
        for m in reversed(msgs):
            if m.get("role") == "assistant" and m.get("content"):
                return m["content"]
        return None

    def _messaging_tool_fired_in_turn(self, session_id: str) -> bool:
        """True if the agent invoked ``send_message_to_owner`` during the
        most recent turn (the span since the latest ``user`` message)."""
        msgs = self.session_db.get_messages(session_id=session_id)
        for m in reversed(msgs):
            if m.get("role") == "user":
                return False
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and fn.get("name") == "send_message_to_owner":
                    return True
        return False

    # ------------------------------------------------------------------ #
    # Agent LRU cache
    # ------------------------------------------------------------------ #

    async def _touch_agent_cache(self, agent_id: str) -> Any:
        """Move ``agent_id`` to the MRU end of the cache. Build if absent.

        Pattern from hermes-agent/gateway/run.py:1264-1276 (the
        OrderedDict-based LRU). Capped at :data:`_AGENT_CACHE_MAX`.
        Build is via the injected ``runtime_factory`` (default
        ``harness.agent.build_runtime``); tests inject a stub to avoid
        spinning up a real LLM client.
        """
        async with self._agent_cache_lock:
            if agent_id in self._agent_cache:
                self._agent_cache.move_to_end(agent_id)
                return self._agent_cache[agent_id]

            if self._runtime_factory is None:
                # No factory — cache is informational only.
                self._agent_cache[agent_id] = None
            else:
                try:
                    runtime = self._runtime_factory(agent_id)
                except Exception:
                    logger.exception(
                        "runtime_factory failed for agent=%s; deferring to webhook",
                        agent_id,
                    )
                    runtime = None
                self._agent_cache[agent_id] = runtime

            while len(self._agent_cache) > _AGENT_CACHE_MAX:
                evicted_id, _ = self._agent_cache.popitem(last=False)
                logger.debug("agent cache evicted %s", evicted_id)
            return self._agent_cache[agent_id]

    # ------------------------------------------------------------------ #
    # Helpers (used by the messaging tool wiring + tests)
    # ------------------------------------------------------------------ #

    def session_key_for(self, source) -> str:
        """Expose the session-key builder so callers don't import it directly."""
        return build_session_key(source)


__all__ = ["GatewayRunner"]
