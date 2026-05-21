# =============================================================================
# CLAWQUEST game server — multi-stage build.
#
# Stage 1 (builder): full devDependencies, run `tsc` (npm run build).
# Stage 2 (runtime): copy dist/ + production node_modules + static assets.
#
# This Dockerfile is intended for the docker-compose local smoke-test
# (see tilegame-harness/deploy/docker-compose.yml). For VPS deployment
# the canonical path is the systemd unit + bare `node dist/index.js`.
# =============================================================================

# ── Stage 1: build ──────────────────────────────────────────────────────────
FROM node:18-alpine AS builder

# better-sqlite3 builds a native addon → needs a C/C++ toolchain at
# install time. python3 is required by node-gyp.
RUN apk add --no-cache --virtual .build-deps python3 make g++

WORKDIR /build

# Lockfile-first for cache efficiency.
COPY package.json package-lock.json ./
RUN npm ci

COPY tsconfig.json ./
COPY src ./src
COPY scripts ./scripts
COPY public ./public

# Compile TypeScript → dist/. tsconfig.json's outDir is ./dist.
RUN npm run build

# Prune devDependencies for the runtime stage (keep node_modules slim).
RUN npm prune --omit=dev


# ── Stage 2: runtime ────────────────────────────────────────────────────────
FROM node:18-alpine

# Run as the unprivileged `node` user that the upstream image ships
# (UID 1000). Avoids root-in-container, mirrors the systemd unit's
# unprivileged `clawquest` user.
WORKDIR /app

# Native sqlite addon was compiled inside the builder; copy the prebuilt
# node_modules tree verbatim — no rebuild on the runtime image.
COPY --from=builder --chown=node:node /build/node_modules ./node_modules
COPY --from=builder --chown=node:node /build/dist ./dist
COPY --from=builder --chown=node:node /build/public ./public
COPY --from=builder --chown=node:node /build/scripts ./scripts
COPY --from=builder --chown=node:node /build/package.json ./package.json
# scripts/admin/*.ts and scripts/action_token.ts run via tsx and import
# from '../src/...' (resolved by tsx at runtime). Ship src/ so the
# operator CLIs (npm run action-token, npm run admin:*) work inside
# the container. ~50KB; cheap relative to ensuring ops tooling works
# in production.
COPY --from=builder --chown=node:node /build/src ./src
COPY --from=builder --chown=node:node /build/tsconfig.json ./tsconfig.json

# The frontend assets live one dir up in the repo (game/frontend/);
# src/index.ts:39 resolves them as path.join(__dirname, '../../frontend').
# That means in-container we need ../frontend relative to /app/dist —
# i.e. /app/frontend. Mounted by docker-compose; if you build this
# image standalone, mount the frontend tree at /app/frontend.

# Default data dir — overridable via DATA_DIR env. The Compose file
# mounts a named volume here so the SQLite DB survives restarts.
ENV DATA_DIR=/data
ENV NODE_ENV=production

# Make the data dir before dropping privileges; the volume mount
# inherits ownership.
RUN mkdir -p /data && chown -R node:node /data /app

USER node

EXPOSE 3000

# Health check — same probe Caddy uses for the public vhost.
# Wget-spider is busybox-included on alpine; no extra deps.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
	CMD wget --spider -q http://127.0.0.1:3000/api/health || exit 1

CMD ["node", "dist/index.js"]
