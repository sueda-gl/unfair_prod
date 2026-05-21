#!/usr/bin/env python3
"""Mint a per-agent webhook token.

Usage:
    python scripts/mint_webhook_token.py <agent_id> [--description "..."]

Prints the plaintext token ONCE — save it now and configure your game
server to send it in the ``X-Tilegame-Token`` header when POSTing to
``/hooks/game/<agent_id>``. The harness stores only the hash; the
plaintext can't be recovered from disk if lost.

To revoke, use the ``token_id`` printed below (8-char handle):

    python scripts/mint_webhook_token.py --revoke <agent_id> <token_id>

To list active tokens for an agent:

    python scripts/mint_webhook_token.py --list <agent_id>
"""

from __future__ import annotations

import argparse
import sys

from harness.loop.webhook_tokens import WebhookTokenStore


def _cmd_mint(args: argparse.Namespace) -> int:
    store = WebhookTokenStore()
    plaintext, entry = store.mint(args.agent_id, description=args.description)
    print(f"✓ minted webhook token for {entry.agent_id}")
    print(f"  token_id: {entry.token_id}    (handle for revocation)")
    print()
    print("  ╭─ SAVE THIS NOW — it won't be shown again ─────────────────────╮")
    print(f"  │ {plaintext}")
    print("  ╰────────────────────────────────────────────────────────────────╯")
    print()
    print("Game server config:")
    print(f"  curl -X POST -H 'X-Tilegame-Token: {plaintext}' \\")
    print(f"       -H 'Content-Type: application/json' \\")
    print(f"       -d '{{\"event\": \"...\"}}' \\")
    print(f"       https://<your-host>/hooks/game/{entry.agent_id}")
    if args.description:
        print()
        print(f"  description: {args.description}")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    store = WebhookTokenStore()
    ok = store.revoke(args.agent_id, args.token_id)
    if ok:
        print(f"✓ revoked {args.token_id} for {args.agent_id}")
        return 0
    print(
        f"✗ no active token matches agent_id={args.agent_id} token_id={args.token_id}",
        file=sys.stderr,
    )
    return 1


def _cmd_list(args: argparse.Namespace) -> int:
    store = WebhookTokenStore()
    tokens = store.list_active(args.agent_id)
    if not tokens:
        print(f"no active tokens for {args.agent_id}")
        return 0
    print(f"active tokens for {args.agent_id}:")
    for t in tokens:
        suffix = f"  ({t.description})" if t.description else ""
        print(f"  {t.token_id}  created {t.created_at}{suffix}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint, revoke, or list per-agent webhook tokens.",
    )
    sub = parser.add_subparsers(dest="cmd", required=False)

    # Default action is `mint` so you can call `mint_webhook_token.py alex`.
    mint = sub.add_parser("mint", help="Generate a new token (default action).")
    mint.add_argument("agent_id")
    mint.add_argument("--description", "-d", default=None)

    revoke = sub.add_parser("revoke", help="Revoke an existing token by token_id.")
    revoke.add_argument("agent_id")
    revoke.add_argument("token_id")

    lst = sub.add_parser("list", help="Show active tokens for an agent.")
    lst.add_argument("agent_id")

    # Convenience: if no subcommand given, treat positional as `mint <agent_id>`
    parser.add_argument("agent_id_positional", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--description", "-d", default=None, help=argparse.SUPPRESS)

    args = parser.parse_args(argv)

    if args.cmd == "mint":
        return _cmd_mint(args)
    if args.cmd == "revoke":
        return _cmd_revoke(args)
    if args.cmd == "list":
        return _cmd_list(args)

    # No subcommand: implicit mint when an agent_id was given positionally.
    if args.agent_id_positional:
        args.agent_id = args.agent_id_positional
        return _cmd_mint(args)

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
