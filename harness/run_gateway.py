"""Boot the messaging gateway — Telegram / Discord adapters wired to AgentRuntime.

Usage:
    .venv/bin/python run_gateway.py

Required setup:
    1. ``.env`` has ``LLM_API_KEY``, ``LLM_MODEL``, ``LLM_PROVIDER`` (already
       set if your ``demo_chat.py`` smoke test worked).
    2. ``.env`` has ``TELEGRAM_BOT_TOKEN`` and/or ``DISCORD_BOT_TOKEN``.
    3. ``~/.tilegame/owner_map.yaml`` maps your platform user_id → agent_id.

Press Ctrl+C to stop. Adapter disconnect is clean.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from harness.agent import build_runtime
from harness.config import Config
from harness.gateway.config import GatewayConfig, Platform
from harness.gateway.delivery import DeliveryRouter
from harness.gateway.owner_registry import OwnerRegistry
from harness.gateway.runner import GatewayRunner
from harness.loop.game_tokens import GameTokenStore
from harness.loop.heartbeat import HeartbeatScheduler
from harness.loop.runtime import AgentRuntime
from harness.loop.scheduled_wake import (
    ScheduledWakeScheduler,
    ScheduledWakeStore,
)
from harness.loop.triggers import Trigger
from harness.loop.webhook import WebhookListener
from harness.loop.webhook_tokens import WebhookTokenStore
from harness.skills.registry import SkillRegistry
from harness.state.session import SessionDB

logger = logging.getLogger("run_gateway")


async def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )

    config = Config.from_env()
    gateway_config = GatewayConfig.from_env()

    if not gateway_config.telegram_bot_token and not gateway_config.discord_bot_token:
        print(
            "No bot tokens configured. Set TELEGRAM_BOT_TOKEN and/or DISCORD_BOT_TOKEN "
            "in .env and try again.",
            file=sys.stderr,
        )
        return 1

    if not gateway_config.owner_map_path.exists():
        print(
            f"Owner map not found at {gateway_config.owner_map_path}.\n"
            "Create it with at least one entry, e.g.:\n"
            "  owners:\n"
            '    - platform: telegram\n'
            '      user_id: "12345"\n'
            "      agent_id: alex\n",
            file=sys.stderr,
        )
        return 1

    owner_registry = OwnerRegistry(gateway_config.owner_map_path)
    if not owner_registry._entries:
        print(f"Owner map at {gateway_config.owner_map_path} is empty.", file=sys.stderr)
        return 1

    # Fail-closed allowlist convenience: if .env didn't set
    # TELEGRAM_ALLOWED_OWNERS, derive it from owner_map.yaml so the user
    # doesn't get silently dropped messages. Same for Discord.
    gateway_config = _auto_allowlist_from_owner_map(gateway_config, owner_registry)

    session_db = SessionDB()
    skill_registry = SkillRegistry()
    delivery_router = DeliveryRouter()
    scheduled_wake_store = ScheduledWakeStore(session_db)
    # Per-agent game action tokens — used by http_call to auth as the
    # agent against the game server (Layer 2 contract §8/§9). One store
    # for the whole process; each agent's build_runtime closure captures
    # (store, agent_id) so the right token is attached on outbound calls.
    game_token_store = GameTokenStore()
    runtime_cache: dict[str, AgentRuntime] = {}

    # Auto-load each agent's filesystem skills at boot. Walks
    # ``<TILEGAME_HOME>/agents/<agent_id>/skills/<skill_name>/`` and loads
    # every subdirectory that contains a SKILL.md. SkillRegistry is process
    # global; per-agent partitioning keeps each agent's skills isolated.
    from pathlib import Path
    home = config.tilegame_home
    for entry in owner_registry._entries:
        agent_skills_root = home / "agents" / entry.agent_id / "skills"
        if not agent_skills_root.exists():
            continue
        for skill_dir in sorted(agent_skills_root.iterdir()):
            if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").exists():
                continue
            try:
                skill_registry.load_skill(entry.agent_id, skill_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "failed to load skill %s for %s: %s",
                    skill_dir, entry.agent_id, exc,
                )

    def get_or_build_runtime(agent_id: str) -> AgentRuntime:
        if agent_id not in runtime_cache:
            logger.info("building runtime for agent_id=%s", agent_id)
            runtime_cache[agent_id] = build_runtime(
                agent_id,
                config=config,
                session_db=session_db,
                skill_registry=skill_registry,
                # Game is wired — http_call needs to reach localhost:3000
                register_http=True,
                register_messaging=True,
                delivery_router=delivery_router,
                owner_registry=owner_registry,
                register_schedule=True,
                scheduled_wake_store=scheduled_wake_store,
                # Game token store — http_call attaches the per-agent
                # Bearer token to outbound game calls. Layer 2 contract §9.
                game_token_store=game_token_store,
            )
        return runtime_cache[agent_id]

    async def dispatch_trigger(trigger: Trigger):
        runtime = get_or_build_runtime(trigger.agent_id)
        return await runtime.handle_trigger(trigger)

    scheduled_wake_scheduler = ScheduledWakeScheduler(
        scheduled_wake_store, trigger_handler=dispatch_trigger
    )

    # WebhookListener handles two surfaces:
    #   - In-process: gateway adapters call inject_owner_message directly
    #     (no HTTP needed for owner messages — same trust boundary).
    #   - HTTP: external systems (your game server) POST to
    #     /hooks/game/<agent_id> to wake an agent. Fail-closed when
    #     TILEGAME_WEBHOOK_TOKEN is unset (all requests get 403).
    webhook_host = os.environ.get("WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    webhook_port = int(os.environ.get("WEBHOOK_PORT", "8765").strip() or "8765")
    # Per-agent token store — preferred path. Mint tokens via
    # scripts/mint_webhook_token.py. Falls back to the shared
    # TILEGAME_WEBHOOK_TOKEN env var if no per-agent token matches.
    webhook_token_store = WebhookTokenStore()
    webhook = WebhookListener(
        trigger_handler=dispatch_trigger,
        token_store=webhook_token_store,
        host=webhook_host,
        port=webhook_port,
    )

    # Heartbeat ticks let the agent wake itself periodically to poll game
    # state, even when nothing else triggered it. Opt-in: set
    # HEARTBEAT_INTERVAL_SECONDS to a positive int to enable. 0 / unset
    # leaves the agent purely reactive (owner messages, game webhooks,
    # scheduled wakes).
    heartbeat_interval = int(
        os.environ.get("HEARTBEAT_INTERVAL_SECONDS", "0").strip() or "0"
    )
    heartbeat = HeartbeatScheduler(handler=dispatch_trigger)

    runner = GatewayRunner(
        config=gateway_config,
        owner_registry=owner_registry,
        session_db=session_db,
        webhook_listener=webhook,
        runtime_factory=get_or_build_runtime,
        delivery_router=delivery_router,
    )

    await runner.start()
    await scheduled_wake_scheduler.start()
    await webhook.start()
    if heartbeat_interval > 0:
        for entry in owner_registry._entries:
            heartbeat.register(entry.agent_id, interval_seconds=heartbeat_interval)
        heartbeat.start()
    _print_startup_banner(
        gateway_config,
        owner_registry,
        webhook_host=webhook_host,
        webhook_port=webhook_port,
        webhook_token_set=bool(os.environ.get("TILEGAME_WEBHOOK_TOKEN", "").strip()),
        heartbeat_interval=heartbeat_interval,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        await stop_event.wait()
    finally:
        print("\nshutting down…")
        if heartbeat_interval > 0:
            await heartbeat.stop()
        await webhook.stop()
        await scheduled_wake_scheduler.stop()
        await runner.stop()
    return 0


def _auto_allowlist_from_owner_map(
    gateway_config: GatewayConfig, owner_registry: OwnerRegistry
) -> GatewayConfig:
    """If a platform's allowlist is empty, populate it from owner_map.yaml."""
    from dataclasses import replace

    tg_allow = list(gateway_config.telegram_allowed_owners)
    dc_allow = list(gateway_config.discord_allowed_owners)
    for entry in owner_registry._entries:
        if entry.platform == Platform.TELEGRAM and entry.user_id not in tg_allow:
            tg_allow.append(entry.user_id)
        elif entry.platform == Platform.DISCORD and entry.user_id not in dc_allow:
            dc_allow.append(entry.user_id)
    return replace(
        gateway_config,
        telegram_allowed_owners=tg_allow,
        discord_allowed_owners=dc_allow,
    )


def _print_startup_banner(
    gateway_config: GatewayConfig,
    owner_registry: OwnerRegistry,
    *,
    webhook_host: str,
    webhook_port: int,
    webhook_token_set: bool,
    heartbeat_interval: int,
) -> None:
    print("\n" + "=" * 60)
    print("tilegame-harness gateway running")
    print("=" * 60)
    if gateway_config.telegram_bot_token:
        print(f"  telegram: connected (allowlist: {gateway_config.telegram_allowed_owners})")
    if gateway_config.discord_bot_token:
        print(f"  discord:  connected (allowlist: {gateway_config.discord_allowed_owners})")
    webhook_status = "with token" if webhook_token_set else "FAIL-CLOSED (no token)"
    print(f"  webhook:  http://{webhook_host}:{webhook_port}/hooks/game/<agent_id> [{webhook_status}]")
    if heartbeat_interval > 0:
        print(f"  heartbeat: every {heartbeat_interval}s for {len(owner_registry._entries)} agent(s)")
    else:
        print("  heartbeat: disabled (set HEARTBEAT_INTERVAL_SECONDS to enable)")
    print("  owners:")
    for entry in owner_registry._entries:
        print(f"    {entry.platform.value}:{entry.user_id} → {entry.agent_id}")
    print("\nDM your bot from one of the allowlisted accounts to chat.")
    print("Ctrl+C to stop.\n")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
