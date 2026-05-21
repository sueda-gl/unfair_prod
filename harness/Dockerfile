# =============================================================================
# tilegame-harness — Python 3.11, OpenAI-compatible LLM client + gateway.
#
# This Dockerfile is intended for the docker-compose local smoke-test
# (see deploy/docker-compose.yml). For VPS deployment the canonical
# path is the systemd unit + a venv next to the source.
# =============================================================================

FROM python:3.11-slim

# Run as an unprivileged user — mirrors the systemd unit's `tilegame`
# user. UID 1000 to match the upstream `node` user convention so
# bind-mounted dotfiles play nicely if the operator pokes around.
RUN groupadd --gid 1000 tilegame \
	&& useradd --uid 1000 --gid tilegame --shell /bin/bash --create-home tilegame

WORKDIR /app

# pyproject.toml + the package tree first — for layer-cache friendliness
# we install editable, so the source must be present at install time.
COPY pyproject.toml README.md ./
COPY harness ./harness
COPY run_gateway.py ./

# .[messaging] pulls in python-telegram-bot + discord.py. dev/extras
# (pytest, ruff) are skipped for the runtime image.
RUN pip install --no-cache-dir -e ".[messaging]"

# TILEGAME_HOME — owner map, webhook tokens, game tokens, session DB,
# bot pool credentials, agent skills. Mounted as a named volume in
# docker-compose so the data survives container rebuilds.
ENV TILEGAME_HOME=/home/tilegame/.tilegame

# Webhook listener binds 127.0.0.1 by default which would only be
# reachable inside the container. Override to 0.0.0.0 so the Caddy
# sidecar (different container, internal Docker network) can reach
# it. The internal Docker network is the trust boundary; Caddy is
# the only thing exposed to the host.
ENV WEBHOOK_HOST=0.0.0.0
ENV WEBHOOK_PORT=8765

RUN mkdir -p /home/tilegame/.tilegame && chown -R tilegame:tilegame /home/tilegame /app

USER tilegame

EXPOSE 8765

# No HEALTHCHECK — the webhook listener is fail-closed without an
# owner_map.yaml + bot token; a plain TCP probe would 200 even when
# the listener is in a broken state. The harness's own banner is the
# canonical readiness signal; the operator reads logs.

CMD ["python", "run_gateway.py"]
