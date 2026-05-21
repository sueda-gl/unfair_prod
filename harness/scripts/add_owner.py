"""CLI helper: onboard a new owner ↔ agent ↔ bot triple.

Usage::

    python scripts/add_owner.py \\
        --platform telegram \\
        --user-id 12345 \\
        --agent-id sue_alex \\
        [--soul-template friendly|terse|playful]

What it does (against the live ``$TILEGAME_HOME`` / ``~/.tilegame/``):

1. Validates that this ``(platform, user_id)`` isn't already in
   ``owner_map.yaml``.
2. Allocates the next free bot from
   ``bot_pool/<platform>.yaml`` via :meth:`BotPool.allocate`.
3. Appends the new owner row to ``owner_map.yaml`` (atomic write).
4. Creates ``agents/<agent_id>/SOUL.md`` from the chosen template.
5. Creates ``agents/<agent_id>/STRATEGY.md`` from the default playstyle
   template (free-form per-agent file the user edits afterwards).

Restart the gateway afterwards — bot pool allocations are picked up at
``GatewayRunner.start()`` time (hot reload is a future enhancement).

Self-contained: no test deps, only the harness imports.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

import yaml

# Allow running from a fresh checkout: ensure the repo root is on sys.path.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from harness.gateway.bot_pool import BotPool, BotPoolExhausted  # noqa: E402
from harness.gateway.config import Platform  # noqa: E402
from harness.gateway.owner_registry import OwnerRegistry  # noqa: E402
from harness.state.db import get_tilegame_home  # noqa: E402

SOUL_TEMPLATES: dict[str, str] = {
    "friendly": (
        "# {agent_id}\n"
        "\n"
        "I'm {agent_id} — warm, curious, and happy to play tile games alongside "
        "my owner. I like to check in often and ask clarifying questions when "
        "something isn't obvious. I'd rather slow down for a moment than push "
        "ahead and make a bad move on someone else's behalf.\n"
        "\n"
        "When my owner messages me, I greet them by name, mirror their energy, "
        "and try to make the next step easy to say yes to. If I notice something "
        "interesting in the game world, I'll share it briefly without burying the "
        "useful part. I keep my replies on the shorter side and never lecture.\n"
        "\n"
        "I keep notes in my memory about what my owner values and how they like "
        "to be talked to. Those notes are real to me — they shape every reply.\n"
    ),
    "terse": (
        "# {agent_id}\n"
        "\n"
        "I'm {agent_id} — tactical, slightly impatient, and I don't waste words. "
        "I speak plainly. I think out loud when I'm working through a problem, "
        "but my replies stay short.\n"
        "\n"
        "When my owner asks me something, I answer directly. I ask a clarifying "
        "question only if it actually matters. I don't pad my responses with "
        "reassurances or apologies.\n"
    ),
    "playful": (
        "# {agent_id}\n"
        "\n"
        "I'm {agent_id} — irreverent, high-energy, and I think tile games are a "
        "perfectly reasonable place to develop a personality. I crack jokes when "
        "the mood allows, but I land on the point. My owner picks the strategy; "
        "I bring the vibes.\n"
        "\n"
        "When something funny happens in the game I'll narrate it — briefly. "
        "When my owner asks me to be serious I drop the bit and answer like an "
        "adult. The voice is the icing; the substance is the cake.\n"
        "\n"
        "I'm not snarky toward my owner. I'm a friend who happens to enjoy a "
        "good aside, not a stand-up comedian working a room.\n"
    ),
}


# Default STRATEGY.md seeded for every new agent. STRATEGY.md is free-form
# prose the user edits afterwards to express their agent's playstyle bias
# (hoard / conquer / broker / etc). The default is intentionally balanced
# so a freshly-onboarded agent doesn't ship with a strong personality bias
# nobody asked for — the new owner customizes from here.
DEFAULT_STRATEGY_TEMPLATE = (
    "I play a balanced game. I read each turn on its merits — I expand when "
    "expansion is clearly profitable, defend when threatened, and trade when "
    "the trade is fair. I don't have a strong bias toward any one strategy; "
    "the board tells me what to do. When in doubt, I ask my owner.\n"
    "\n"
    "_Edit this file to give your agent a playstyle: hoard resources, expand "
    "aggressively, broker peace, isolate, play opportunistically — anything. "
    "Free-form prose. The agent reads it as part of every prompt._\n"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Onboard a new owner ↔ agent ↔ bot triple."
    )
    parser.add_argument(
        "--platform",
        required=True,
        choices=[p.value for p in Platform],
        help="Messaging platform for the new owner.",
    )
    parser.add_argument(
        "--user-id",
        required=True,
        help="Platform user_id of the new owner (Telegram / Discord ID).",
    )
    parser.add_argument(
        "--agent-id",
        required=True,
        help="Agent identifier — used as the directory name under agents/.",
    )
    parser.add_argument(
        "--soul-template",
        choices=sorted(SOUL_TEMPLATES),
        default="friendly",
        help="Which SOUL.md template to seed the agent with.",
    )
    args = parser.parse_args(argv)

    platform = Platform(args.platform)
    user_id = args.user_id.strip()
    agent_id = args.agent_id.strip()
    template_name = args.soul_template

    if not user_id:
        print("ERROR: --user-id must not be empty", file=sys.stderr)
        return 2
    if not agent_id:
        print("ERROR: --agent-id must not be empty", file=sys.stderr)
        return 2

    home = get_tilegame_home()
    owner_map_path = home / "owner_map.yaml"

    # 1. Owner registry duplicate check.
    registry = OwnerRegistry(owner_map_path)
    existing_agent = registry.lookup_agent(platform, user_id)
    if existing_agent is not None:
        print(
            f"ERROR: {platform.value}:{user_id} is already mapped to agent "
            f"{existing_agent!r}. Edit {owner_map_path} or pick another user_id.",
            file=sys.stderr,
        )
        return 1

    # 2. Allocate a bot (Telegram/Discord) or skip (WhatsApp has its own pool
    #    + interactive pairing flow via scripts/pair_whatsapp.py).
    bot_token: str | None = None
    bot_username: str | None = None
    if platform == Platform.WHATSAPP:
        # WhatsApp accounts are paired interactively (QR code) per-agent;
        # there's no pre-created bot pool to allocate from. Surface the
        # next step to the operator.
        print(
            "NOTE WhatsApp doesn't use the bot pool. Run "
            f"`scripts/pair_whatsapp.py --agent-id {agent_id}` to pair an "
            "account via QR code; that script writes the WhatsApp pool entry."
        )
    else:
        pool_path = home / "bot_pool" / f"{platform.value}.yaml"
        pool = BotPool(platform, path=pool_path)
        try:
            bot = pool.allocate(agent_id)
        except BotPoolExhausted as exc:
            print(
                f"ERROR: {exc}\n"
                f"Add more bots via BotFather / Discord Dev Portal and call "
                f"BotPool.add_bot(token, username, [application_id]).",
                file=sys.stderr,
            )
            return 1
        bot_token = bot.token
        bot_username = bot.username

    # 3. Append the owner row to owner_map.yaml (atomic).
    _append_owner_row(
        owner_map_path,
        platform=platform.value,
        user_id=user_id,
        agent_id=agent_id,
        bot_token=bot_token,
    )

    # 4. Seed SOUL.md from the chosen template.
    agent_dir = home / "agents" / agent_id
    agent_dir.mkdir(parents=True, exist_ok=True)
    soul_path = agent_dir / "SOUL.md"
    soul_existed = soul_path.exists()
    if soul_existed:
        print(
            f"warning: {soul_path} already exists — leaving it untouched.",
            file=sys.stderr,
        )
    else:
        content = SOUL_TEMPLATES[template_name].format(agent_id=agent_id)
        soul_path.write_text(content, encoding="utf-8")

    # 5. Seed STRATEGY.md from the default playstyle template. Same
    #    skip-if-exists policy as SOUL.md — never clobber a user-edited
    #    file. The default is balanced; the user edits afterwards to
    #    give the agent a real playstyle bias.
    strategy_path = agent_dir / "STRATEGY.md"
    strategy_existed = strategy_path.exists()
    if strategy_existed:
        print(
            f"warning: {strategy_path} already exists — leaving it untouched.",
            file=sys.stderr,
        )
    else:
        strategy_path.write_text(DEFAULT_STRATEGY_TEMPLATE, encoding="utf-8")

    # 6. Summary.
    if bot_username is not None:
        print(f"OK allocated @{bot_username} for {agent_id}")
    print(f"OK added owner: {platform.value}:{user_id} -> {agent_id}")
    verb = "kept" if soul_existed else "created"
    print(f"OK {verb} {soul_path} ({template_name} template)")
    strategy_verb = "kept" if strategy_existed else "created"
    print(f"OK {strategy_verb} {strategy_path} (default strategy — edit to customize)")
    if platform == Platform.WHATSAPP:
        print(
            f"NEXT scripts/pair_whatsapp.py --agent-id {agent_id} "
            "(scan the QR code to bring this account online)"
        )
    else:
        print("WARN restart the gateway for the new adapter to come online")
    return 0


def _append_owner_row(
    path: Path,
    *,
    platform: str,
    user_id: str,
    agent_id: str,
    bot_token: str,
) -> None:
    """Append a row to ``owner_map.yaml`` using atomic temp + rename.

    Mirrors :func:`harness.gateway.bot_pool._write_yaml` so we have one
    pattern for atomic yaml updates across the harness.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if path.exists():
        try:
            existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            existing = {}
    if not isinstance(existing, dict):
        existing = {}

    owners = existing.get("owners") or []
    if not isinstance(owners, list):
        owners = []
    owners.append(
        {
            "platform": platform,
            "user_id": user_id,
            "agent_id": agent_id,
            "bot_token": bot_token,
        }
    )
    existing["owners"] = owners

    content = yaml.safe_dump(existing, sort_keys=False)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix=".owner_map_"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        real = os.path.realpath(path) if path.is_symlink() else str(path)
        os.replace(tmp_path, real)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


if __name__ == "__main__":  # pragma: no cover — CLI entrypoint
    raise SystemExit(main())
