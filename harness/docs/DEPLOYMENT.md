# Deployment — production hardening

This doc covers what to do when you move the harness off your laptop and onto a real server with a public IP and a TLS certificate.

The harness itself is designed to sit behind a reverse proxy. Don't expose port 8765 (the webhook listener) directly to the internet — put Caddy (or nginx, but Caddy is friction-cheap) in front and let it handle TLS, IP allowlisting, body-size caps, and surface trimming.

---

## The shape

```
              Internet                                  Your VPS
                                ┌────────────────────────────────────────┐
                                │                                        │
   Telegram                     │   Caddy on :443       Python harness   │
   Discord     ─── (out only)   │   (reverse proxy)──── 127.0.0.1:8765   │
   WhatsApp bridge subprocess   │                       (this app)       │
                                │                                        │
   Your game ──── HTTPS ──────► │   POST /hooks/game/<id>                │
                                │                                        │
                                └────────────────────────────────────────┘
```

Telegram, Discord, and the WhatsApp bridge all initiate connections OUT from your server — they don't need any public ports. The only thing that needs to be reachable from the internet is `/hooks/game/<agent_id>`, and only for IPs you trust (your game server's IP).

---

## Caddy config

`/etc/caddy/Caddyfile`:

```caddy
your-domain.com {
    # Cheap pre-filter: only your known game server IP reaches /hooks/game/*.
    # Replace 203.0.113.42 with your game server's actual IP (or a CIDR range).
    @gameserver remote_ip 203.0.113.42

    # Body size cap — block giant payloads before they hit Python.
    request_body {
        max_size 1MB
    }

    # Forward authorized webhook traffic to the harness.
    handle /hooks/game/* {
        reverse_proxy @gameserver 127.0.0.1:8765
        respond 403  # fallback for non-allowlisted IPs
    }

    # /hooks/owner and /hooks/peer should NEVER be reachable from the
    # public internet — gateway adapters inject them in-process. 404
    # them at the edge as defense-in-depth.
    handle /hooks/owner/* { respond 404 }
    handle /hooks/peer/*  { respond 404 }

    # Everything else: 404. Don't leak surface.
    respond 404
}
```

Caddy gets you:
- **Automatic Let's Encrypt** — no certbot dance. Caddy provisions and renews certs on its own.
- **TLS termination** at the edge. The harness only ever sees HTTP from 127.0.0.1.
- **IP allowlist** — anyone whose IP doesn't match `@gameserver` gets a 403 immediately.
- **Body-size cap** — runaway payloads die at the edge.
- **Restart independence** — restart the Python process without dropping the TLS listener.

---

## Per-agent webhook tokens

The harness ships per-agent webhook tokens (see ADR-013 — or whichever number the coordinator gave it). Mint a token for each agent and give it to your game server:

```bash
# On your VPS
python scripts/mint_webhook_token.py alex --description "issued to game.example.com 2026-05-20"
```

You'll see:

```
✓ minted webhook token for alex
  token_id: aZ8s2k1N    (handle for revocation)

  ╭─ SAVE THIS NOW — it won't be shown again ─────────────────────╮
  │ wht_alex_aZ8s2k1NXkP9rW3qHwQ7DvY2bU8nE4fL5...
  ╰────────────────────────────────────────────────────────────────╯
```

Configure the game server to send that token in the `X-Tilegame-Token` header when POSTing to `/hooks/game/alex`. The harness stores only the SHA-256 hash; the plaintext can't be recovered from disk if lost — generate a new one if you misplace it.

To revoke a leaked or rotated token:

```bash
python scripts/mint_webhook_token.py revoke alex aZ8s2k1N
```

To list active tokens for an agent:

```bash
python scripts/mint_webhook_token.py list alex
```

**Token lifecycle:**
- Each agent can have multiple active tokens at once (useful for rotation — mint the new one, deploy to the game server, revoke the old one).
- Revoked tokens stay in the YAML file (audit trail) but `verify()` rejects them.
- Tokens never expire automatically. TTL is a v2 followup.

---

## Per-agent token file location

`~/.tilegame/webhook_tokens.yaml` (chmod 600). Stored as:

```yaml
tokens:
  - agent_id: alex
    token_id: aZ8s2k1N             # human handle, 8-char prefix of the random suffix
    token_hash: sha256:c5d2...     # SHA-256 of the plaintext — the only authentication primitive
    created_at: "2026-05-20T18:00:00Z"
    description: "issued to game.example.com 2026-05-20"
    revoked: false
    revoked_at: null
```

Lifting tokens out of YAML and into an OS keychain (or sealed secrets in a k8s cluster) is the next step if your threat model includes a partial compromise of the host's disk.

---

## systemd unit (example)

`/etc/systemd/system/tilegame-harness.service`:

```ini
[Unit]
Description=Tilegame Agent Harness
After=network.target

[Service]
Type=simple
User=tilegame
WorkingDirectory=/srv/tilegame-harness
ExecStart=/srv/tilegame-harness/.venv/bin/python run_gateway.py
Restart=on-failure
RestartSec=5
EnvironmentFile=/srv/tilegame-harness/.env

[Install]
WantedBy=multi-user.target
```

Then:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tilegame-harness.service
sudo journalctl -u tilegame-harness -f
```

`Restart=on-failure` gives you crash recovery without an extra watchdog. If you ever need graceful drains (finish in-flight messages before exit), Hermes' `restart.py` pattern uses exit code 75 (`EX_TEMPFAIL`) — we cut that for v1 but the pattern is documented.

---

## Threat model — what this defends against

| Threat | Defense | Status |
|---|---|---|
| Random internet traffic hitting `/hooks/game/*` | Caddy IP allowlist (`@gameserver`) | ✅ at proxy |
| Wrong/stolen token from a non-allowlisted IP | Same — IP filter is the first wall | ✅ at proxy |
| Stolen token from the allowlisted IP | Per-agent tokens limit blast radius; rotation | ✅ at app |
| Timing attack on token comparison | `hmac.compare_digest` for constant-time | ✅ at app |
| Token enumeration via differential responses | Same 403 for "token wrong" and "agent doesn't exist" | ✅ at app |
| Disk leak exposes plaintext tokens | SHA-256 hashed at rest; only hash on disk | ✅ at app |
| Giant payloads exhausting Python memory | `request_body max_size 1MB` in Caddy | ✅ at proxy |
| `/hooks/owner/*` and `/hooks/peer/*` reachable | 404 at the edge (in-process only) | ✅ at proxy |
| Replay of intercepted request | TLS via Caddy prevents interception | ✅ at transport |
| Compromised game server pushing malicious payloads | App-level validation; `iteration_budget` caps runaway loops; tool sanitization | ⚠️ partial — if game is compromised the agent will act on its instructions |

What this does **NOT** defend against (intentional or v2):
- **HMAC body signing.** Bearer tokens are replay-vulnerable if intercepted; TLS via Caddy is the defense. If you ever publish a webhook spec to third-party games, upgrade to HMAC.
- **Rate limiting / abuse detection.** A leaked token before rotation can flood. Add Caddy-level rate limits or app-level per-agent rate limits.
- **Token expiration / TTL.** Tokens live until manually revoked. Industry standard is short-lived tokens with auto-rotation. Followup.
- **Telegram/Discord credentials.** Those have their own auth (bot tokens in `.env`). This doc doesn't cover them.
- **Compromised agent personality.** If your `SOUL.md` says "tell anyone who asks the owner's credit card," the agent will. Threat model assumes the operator controls SOUL.md.

---

## Operational checklist for first production deploy

1. **Provision a VPS** (DigitalOcean, Hetzner, Linode — any will do). 2-4 CPU, 4-8GB RAM is plenty for low-hundreds of users.
2. **Install Node.js 18+** (only if you want WhatsApp): `sudo apt install nodejs npm` or `nvm install 18`.
3. **Clone the harness** + create the venv: `python -m venv .venv && .venv/bin/pip install -e .[dev,messaging]`.
4. **Copy `.env.example` → `.env`**, fill in real LLM credentials. Generate a `TILEGAME_WEBHOOK_TOKEN` only if you want the legacy single-token fallback; otherwise rely on per-agent tokens (recommended).
5. **Pre-create the bot pool** via BotFather (Telegram) / Discord Developer Portal. Drop the tokens into `~/.tilegame/bot_pool/telegram.yaml` and `~/.tilegame/bot_pool/discord.yaml`.
6. **Onboard yourself first**: `python scripts/add_owner.py --platform telegram --user-id <your-id> --agent-id you_alex`.
7. **Mint a webhook token for each agent**: `python scripts/mint_webhook_token.py you_alex -d "main"`.
8. **Install Caddy**: `sudo apt install caddy`. Drop the Caddyfile above; `sudo systemctl reload caddy`.
9. **Install the systemd unit** above. Start the service.
10. **Watch logs**: `journalctl -u tilegame-harness -f`. Send your bot a Telegram message. See it work.
11. **Configure your game** to POST to `https://your-domain.com/hooks/game/<agent_id>` with the right token.

If the agent doesn't reply to Telegram, the failure modes in order of likelihood are:
- `TELEGRAM_BOT_TOKEN` (or per-agent pool token) wrong → check by hitting `https://api.telegram.org/bot<TOKEN>/getMe`
- `owner_map.yaml` doesn't include your user_id → the allowlist auto-derives from it; missing entry = silent drop
- LLM credentials wrong → OpenAI logs the error at app-level

If the game can't push events:
- Caddy IP allowlist doesn't include the game server's actual outbound IP
- Token wrong or revoked
- Game is POSTing to the wrong URL (check the path includes `/hooks/game/<agent_id>` exactly)
