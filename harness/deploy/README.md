# Deployment runbook

This is the **operator's** doc — what to run, in what order, on a fresh
VPS, to put both the game (CLAWQUEST) and the harness (tilegame) into
production behind Caddy. The Caddy + systemd patterns generalize the
single-service guide in `../docs/DEPLOYMENT.md`; everything there still
applies to the harness side, and is not repeated here.

For the security model and the application-layer auth contract, read
`../docs/security/LAYER2-CONTRACT.md`.

---

## What you're deploying

Two services, one VPS, one operator user.

```
                       Internet
                          │
              ┌───────────┴───────────┐
              │                       │
   game.example.com           hooks.example.com
              │                       │
              ▼                       ▼
         ┌────────────────────────────────────┐
         │  Caddy (auto-HTTPS, IP allowlist)  │
         └────────────────────────────────────┘
              │                       │
              ▼                       ▼
       127.0.0.1:3000          127.0.0.1:8765
              │                       │
              ▼                       ▼
       clawquest-game          tilegame-harness
       (Node 18, SQLite)       (Python 3.11, asyncio)
              │                       │
              ▼                       ▼
       /var/lib/clawquest   /home/tilegame/.tilegame
       (data, owned by      (sessions, tokens, bot
        clawquest user)      pool, agent skills)
```

Two unprivileged Linux users (`clawquest`, `tilegame`), each owning
their own data dir. The systemd units in `systemd/` apply
`ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, and
`ReadWritePaths=` to lock each service to its data dir.

---

## Production VPS setup

### 1. Provision

Any cheap VPS works. 2 vCPU / 4 GB RAM is plenty for low-hundreds of
users. Ubuntu 22.04 LTS is the assumed base; other distros need minor
adjustments to package names.

### 2. System packages

```bash
sudo apt update
sudo apt install -y caddy nodejs npm python3.11 python3.11-venv \
                    git sqlite3 build-essential
```

If your distro's `nodejs` is too old (`node -v` must be ≥18), use nvm
or NodeSource. Caddy comes from the Cloudsmith repo per their
official install guide.

### 3. Users + dirs

```bash
sudo useradd --system --create-home --shell /bin/bash clawquest
sudo useradd --system --create-home --shell /bin/bash tilegame
sudo mkdir -p /srv/clawquest-game /srv/tilegame-harness
sudo mkdir -p /var/lib/clawquest/data
sudo chown clawquest:clawquest /var/lib/clawquest /var/lib/clawquest/data
sudo chmod 0700 /var/lib/clawquest /var/lib/clawquest/data
sudo mkdir -p /home/tilegame/.tilegame
sudo chown tilegame:tilegame /home/tilegame/.tilegame
sudo chmod 0700 /home/tilegame/.tilegame
```

### 4. Clone the repos

```bash
sudo -u clawquest git clone https://github.com/your-org/clawquest.git /srv/clawquest-game
sudo -u tilegame  git clone https://github.com/your-org/tilegame-harness.git /srv/tilegame-harness
```

### 5. Install game deps + build

```bash
cd /srv/clawquest-game/server
sudo -u clawquest npm ci
sudo -u clawquest npm run build
sudo -u clawquest cp .env.example .env
# Edit /srv/clawquest-game/server/.env — at minimum set:
#   PORT=3000
#   DATA_DIR=/var/lib/clawquest/data
#   BASE_URL=https://game.example.com
#   NODE_ENV=production
sudo chmod 0600 /srv/clawquest-game/server/.env
sudo chown clawquest:clawquest /srv/clawquest-game/server/.env
```

### 6. Install harness deps

```bash
cd /srv/tilegame-harness
sudo -u tilegame python3.11 -m venv .venv
sudo -u tilegame .venv/bin/pip install -e ".[messaging]"
sudo -u tilegame cp .env.example .env
# Edit /srv/tilegame-harness/.env — at minimum set:
#   LLM_API_KEY=...
#   LLM_BASE_URL=...
#   LLM_MODEL=...
#   TELEGRAM_BOT_TOKEN=...    (and/or DISCORD_BOT_TOKEN)
#   WEBHOOK_HOST=127.0.0.1
#   WEBHOOK_PORT=8765
sudo chmod 0600 /srv/tilegame-harness/.env
sudo chown tilegame:tilegame /srv/tilegame-harness/.env
```

Create the owner map:

```bash
sudo -u tilegame tee /home/tilegame/.tilegame/owner_map.yaml > /dev/null <<'EOF'
owners:
  - platform: telegram
    user_id: "YOUR_TELEGRAM_USER_ID"
    agent_id: alex
EOF
sudo chmod 0600 /home/tilegame/.tilegame/owner_map.yaml
```

### 7. Mint tokens

**Webhook token (game → harness):**

```bash
cd /srv/tilegame-harness
sudo -u tilegame .venv/bin/python scripts/mint_webhook_token.py alex \
  --description "issued to game.example.com $(date -u +%Y-%m-%d)"
# Copy the printed wht_alex_... token. You'll paste it into the game DB.
```

**Action token (harness → game):**

```bash
cd /srv/clawquest-game/server
sudo -u clawquest npm run action-token mint alex \
  --description "issued to harness $(date -u +%Y-%m-%d)"
# Copy the printed agt_alex_... token. Hand it to the harness:
sudo -u tilegame .venv/bin/python \
  /srv/tilegame-harness/scripts/add_game_token.py alex "agt_alex_..."
```

For the inverse direction (game stores the harness's webhook token so
it can authenticate when pushing events), the game's `/api/agent/join`
flow accepts a `webhook_token` field. Set that to the `wht_alex_...`
plaintext from above.

### 8. Install systemd units

```bash
sudo cp /srv/tilegame-harness/deploy/systemd/clawquest-game.service /etc/systemd/system/
sudo cp /srv/tilegame-harness/deploy/systemd/tilegame-harness.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now clawquest-game.service
sudo systemctl enable --now tilegame-harness.service
sudo systemctl status clawquest-game tilegame-harness
```

If `systemctl status` shows either unit as `failed`, follow the
journal:

```bash
sudo journalctl -u clawquest-game -f
sudo journalctl -u tilegame-harness -f
```

### 9. Install Caddy config

```bash
sudo cp /srv/tilegame-harness/deploy/Caddyfile /etc/caddy/Caddyfile
# Edit /etc/caddy/Caddyfile — REPLACE:
#   - game.example.com  → your real game hostname
#   - hooks.example.com → your real hooks hostname
#   - 203.0.113.42      → your game server's real outbound IP
#   - ops@example.com   → an email you actually read (Let's Encrypt
#                          notices land here)
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Note: the topology assumed by this Caddyfile is **one VPS hosts both
services**, so "game server" and "harness server" are the same machine.
The `@gameserver remote_ip` allowlist on `hooks.example.com` is then
the IP of any **external** game-like client that POSTs into the
webhook (e.g. another machine running a CLAWQUEST instance against
this harness). If you only ever push from localhost, you can replace
the `@gameserver` matcher with `127.0.0.1/32`.

### 10. Point DNS

Add `A` records:

```
game.example.com    A    <vps-public-ip>
hooks.example.com   A    <vps-public-ip>
```

TTL 300s is fine. Wait for propagation (5 min usually). Caddy will
provision Let's Encrypt certs on first request — first hit can take a
few seconds. Watch `journalctl -u caddy -f` if anything looks off.

### 11. Smoke test the deploy

```bash
# Game public surface — should answer 200.
curl -s https://game.example.com/api/health

# Loopback-only — Caddy 404s at the edge.
curl -s -o /dev/null -w "%{http_code}\n" https://game.example.com/api/agent/alex/world
# expect: 404

# Hooks vhost from a NON-allowlisted IP — expect 403.
# (Test from a machine that isn't in the @gameserver allowlist.)
curl -s -o /dev/null -w "%{http_code}\n" https://hooks.example.com/hooks/game/alex
# expect: 403

# Hooks loopback-only — 404 regardless of IP.
curl -s -o /dev/null -w "%{http_code}\n" https://hooks.example.com/hooks/owner/anything
# expect: 404
```

If those four lines pass, the edge config is correct.

---

## Local smoke test (docker-compose)

For verifying that the Caddyfile + Dockerfiles + service wiring are
internally consistent without a real VPS:

```bash
cd /srv/tilegame-harness/deploy   # or wherever you cloned the repo
docker-compose build              # ~2 minutes first time
docker-compose up -d
sleep 10                          # let Node + Python boot

# Same four assertions as above, but against the local stack:
curl -s http://localhost:8080/api/health
# expect: {"status":"ok","game":"CLAWQUEST","version":"2.0.0"}

curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8080/api/agent/alex/world
# expect: 404 (loopback-only)

curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8080/api/admin/tick/status
# expect: 404 (loopback-only)

curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8081/hooks/owner/foo
# expect: 404 (loopback-only)

docker-compose down
```

**Limitations of the local smoke test:**

- HTTP only — `Caddyfile.local` disables auto-HTTPS. The production
  `Caddyfile` uses placeholder hostnames + Let's Encrypt and won't
  bind cleanly without real DNS.
- The harness container's gateway will exit (and restart-loop) without
  real bot credentials and an `owner_map.yaml`. That's expected; the
  test's purpose is to verify the Caddy edge config, not to boot a
  functional gateway. The webhook listener still becomes reachable
  during the brief startup window each restart; if you want it
  permanently up, drop a minimal `owner_map.yaml` into the
  `deploy_tilegame-home` volume and supply a `TELEGRAM_BOT_TOKEN` in
  `deploy/.env`.
- The IP allowlist on `/hooks/game/*` is dropped in `Caddyfile.local`
  (otherwise nothing would be reachable from the host). The production
  `Caddyfile` is the source of truth for that policy.

---

## Backups

SQLite is small and easy to back up safely with `.backup`, which
takes a consistent snapshot without locking writes for more than a
few ms. Cron this on the VPS:

```bash
# /usr/local/bin/clawquest-backup.sh
#!/usr/bin/env bash
set -euo pipefail
TS=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR=/var/backups/clawquest
mkdir -p "$BACKUP_DIR"

# Game DB
sudo -u clawquest sqlite3 /var/lib/clawquest/data/clawquest.db \
  ".backup '$BACKUP_DIR/clawquest-$TS.db'"

# Harness session DB (path may differ — adjust if you changed TILEGAME_HOME)
sudo -u tilegame sqlite3 /home/tilegame/.tilegame/sessions.db \
  ".backup '$BACKUP_DIR/sessions-$TS.db'" 2>/dev/null || true

# Ship to B2 (or S3 / R2). Requires `rclone` configured with a remote
# called `b2` and a bucket called `clawquest-backups`.
rclone copy "$BACKUP_DIR/clawquest-$TS.db" b2:clawquest-backups/game/
rclone copy "$BACKUP_DIR/sessions-$TS.db" b2:clawquest-backups/harness/ 2>/dev/null || true

# Keep 14 days of local snapshots.
find "$BACKUP_DIR" -name '*.db' -mtime +14 -delete
```

```bash
sudo chmod +x /usr/local/bin/clawquest-backup.sh
# Daily at 03:17 UTC (off-peak, off-the-hour to avoid backup storms).
echo "17 3 * * * root /usr/local/bin/clawquest-backup.sh" \
  | sudo tee /etc/cron.d/clawquest-backup
```

Also back up the harness's secret files (these are not in the DB):

- `/home/tilegame/.tilegame/owner_map.yaml`
- `/home/tilegame/.tilegame/webhook_tokens.yaml`
- `/home/tilegame/.tilegame/game_tokens.yaml`
- `/home/tilegame/.tilegame/bot_pool/`
- `/home/tilegame/.tilegame/agents/*/skills/`

These rarely change; a weekly `tar -czf` shipped to the same bucket is
fine. Encrypt with `age` or `gpg` before shipping — they contain
plaintext bot tokens.

---

## Troubleshooting

### "Caddy says 403 for everything from my game server"

The game server's outbound IP doesn't match `@gameserver` in the
`hooks.example.com` block. Confirm:

```bash
# On the game server:
curl -s https://ifconfig.me
# On the harness VPS:
grep remote_ip /etc/caddy/Caddyfile
```

If they don't match, edit the Caddyfile and `systemctl reload caddy`.
Cloud providers (AWS, GCP, etc.) can rotate outbound IPs for managed
services — pin to a NAT IP or use a CIDR range.

### "Caddy can't get a cert"

Let's Encrypt's HTTP-01 challenge needs port 80 reachable from the
internet to the VPS. If port 80 is firewalled, certs won't issue.

```bash
sudo ss -tlnp | grep ':80'    # confirm Caddy is bound to :80
sudo ufw allow 80/tcp         # if you're using ufw
sudo journalctl -u caddy | grep -i 'error\|challenge'
```

DNS-01 is the alternative if you can't open port 80 — see Caddy docs.

### "systemctl says ProtectHome=true is blocking ~/.tilegame"

`ProtectHome=true` makes `/home/*` invisible to the unit by default.
`ReadWritePaths=/home/tilegame/.tilegame` punches a specific hole. If
you changed `TILEGAME_HOME` to a different path, update
`ReadWritePaths` in `tilegame-harness.service` to match.

### "Game says 'database is locked'"

WAL mode is enabled (`db.pragma('journal_mode = WAL')` in
`db/database.ts`), which should keep this rare. The most common cause
is a backup script using `cp` instead of `sqlite3 .backup` — see the
backup section above.

### "Harness boots then dies immediately"

Check `journalctl -u tilegame-harness -n 50`. The fail-closed exits
all print a one-line diagnostic to stderr:

- `No bot tokens configured` → set `TELEGRAM_BOT_TOKEN` or
  `DISCORD_BOT_TOKEN` in `/srv/tilegame-harness/.env`.
- `Owner map not found at ...` → create
  `/home/tilegame/.tilegame/owner_map.yaml`.
- `Owner map at ... is empty` → the file exists but has no `owners:`
  entries.

The harness's other failure modes (LLM API down, Telegram outage) do
NOT exit the process — they log and continue.

### "404s I expected 200s, and vice versa"

The Caddyfile uses `handle` directives in order; narrower paths must
come first. The defense-in-depth 404s for `/api/agent/*`,
`/api/action/*`, `/api/admin/*` are placed before the catch-all
`handle { reverse_proxy ... }`. If you edit the file, keep that
ordering — `caddy validate` won't catch the ordering bug, only
runtime testing will.

---

## See also

- `../docs/DEPLOYMENT.md` — the original single-service deployment
  guide (harness only). The patterns here generalize it; nothing in
  the original doc is wrong, just narrower in scope.
- `../docs/security/LAYER2-CONTRACT.md` — the application-layer auth
  contract (per-agent action tokens). Layer 2 is what protects the
  game's mutating endpoints if a future Caddy mis-config exposes them.
- `./Caddyfile` — production Caddyfile with placeholders.
- `./Caddyfile.local` — local-only variant for the docker-compose
  smoke test.
- `./systemd/clawquest-game.service` — hardened systemd unit for the
  game.
- `./systemd/tilegame-harness.service` — hardened systemd unit for the
  harness.
- `./docker-compose.yml` — local smoke-test stack mirroring the VPS
  topology.
