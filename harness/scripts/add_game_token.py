#!/usr/bin/env python3
"""Add, list, or remove a per-agent game action token.

The plaintext token is minted on the game server (``npm run action-token
mint <agent_id>``) and copied here. The harness sends it on every
outbound :func:`http_call` to a URL whose origin matches
:attr:`Config.game_base_url` so the game can verify the request came
from the right agent's harness instance.

Usage::

    # Add a token (paste-from-game flow).
    python scripts/add_game_token.py <agent_id> <plaintext_token> [--description "..."]

    # List existing tokens for an agent.
    python scripts/add_game_token.py list <agent_id>

    # Drop every token for an agent (prep for re-add after rotation).
    python scripts/add_game_token.py remove <agent_id>

Shape mirrors :mod:`scripts.mint_webhook_token` so operator muscle
memory transfers (Layer 2 contract §10).
"""

from __future__ import annotations

import argparse
import sys

from harness.loop.game_tokens import GameTokenStore


def _cmd_add(args: argparse.Namespace) -> int:
    """Validate the prefix-match-agent invariant, then append."""
    agent_id = args.agent_id
    token = args.token
    expected_prefix = f"agt_{agent_id}_"
    if not token.startswith(expected_prefix):
        # Catches paste-into-wrong-agent mistakes — e.g. running this as
        # `alex` with a `agt_sam_...` token. Contract §10 requires this.
        print(
            f"✗ token does not start with {expected_prefix!r}; "
            f"refusing to add (was it minted for the right agent?)",
            file=sys.stderr,
        )
        return 1

    store = GameTokenStore()
    entry = store.add(agent_id, token, description=args.description)
    # NEVER print the plaintext token back — we just confirm the add.
    print(f"✓ added game token for {entry.agent_id}")
    print(f"  added_at: {entry.added_at}")
    if entry.description:
        print(f"  description: {entry.description}")
    print()
    print("The harness will attach this token automatically on outbound")
    print("http_call requests to the game URL configured by GAME_BASE_URL.")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = GameTokenStore()
    tokens = store.list_for(args.agent_id)
    if not tokens:
        print(f"no game tokens for {args.agent_id}")
        return 0
    print(f"game tokens for {args.agent_id}:")
    for t in tokens:
        # Don't print the plaintext token — just a redacted preview so
        # the operator can confirm the right token is in place. The
        # 12-char prefix (`agt_<agent_id>_`) is recoverable from the
        # agent_id alone, so it's safe to show in full.
        preview = (
            f"{t.token[:12]}...{t.token[-4:]}"
            if len(t.token) > 16
            else f"{t.token[:8]}..."
        )
        suffix = f"  ({t.description})" if t.description else ""
        print(f"  added {t.added_at}  token={preview}{suffix}")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    store = GameTokenStore()
    count = store.remove(args.agent_id)
    if count == 0:
        print(f"no game tokens to remove for {args.agent_id}")
        return 0
    print(f"✓ removed {count} game token(s) for {args.agent_id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Bare-positional shape: `add_game_token.py <agent_id> <token>` implies
    # add. Detect this BEFORE building the subparsers so argparse doesn't
    # try to interpret `<agent_id>` as a subcommand.
    raw_argv = argv if argv is not None else sys.argv[1:]
    known_verbs = {"add", "list", "remove", "-h", "--help"}
    is_implicit_add = (
        len(raw_argv) >= 2
        and raw_argv[0] not in known_verbs
        and not raw_argv[0].startswith("-")
    )
    if is_implicit_add:
        raw_argv = ["add", *raw_argv]

    parser = argparse.ArgumentParser(
        description=(
            "Add, list, or remove per-agent game action tokens. "
            "Paste-from-game flow: the game's `npm run action-token mint <id>` "
            "prints the plaintext exactly once; copy it here."
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=False)

    add = sub.add_parser("add", help="Add a token (default action).")
    add.add_argument("agent_id")
    add.add_argument("token")
    add.add_argument("--description", "-d", default=None)

    lst = sub.add_parser("list", help="Show tokens for an agent.")
    lst.add_argument("agent_id")

    rm = sub.add_parser("remove", help="Drop all tokens for an agent.")
    rm.add_argument("agent_id")

    args = parser.parse_args(raw_argv)

    if args.cmd == "add":
        return _cmd_add(args)
    if args.cmd == "list":
        return _cmd_list(args)
    if args.cmd == "remove":
        return _cmd_remove(args)

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
