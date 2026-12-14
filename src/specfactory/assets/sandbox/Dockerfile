# specfactory sandbox for Python projects managed with uv. One pinned image per line.
# Build with:  specfactory sandbox build <line>
# Holds Python, uv, Node, the pi coding agent, ruff, and every dependency in the line's
# uv.lock, so build, lint and tests run with NO network. For other stacks, point
# [sandbox] dockerfile in lines/<line>.toml at your own Dockerfile that keeps the same
# contract (user 1000, /workspace, `pi` on PATH, offline-ready dependencies).

FROM node:22-bookworm-slim

ARG UV_VERSION=0.9.5
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /uvx /usr/local/bin/

RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates git ripgrep \
 && rm -rf /var/lib/apt/lists/*

ARG PI_VERSION=1.5.2
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION}

ARG PYTHON_VERSION=3.12
ARG RUFF_VERSION=0.14.3
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_TOOL_DIR=/opt/uv-tools \
    UV_CACHE_DIR=/opt/uv-cache \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy
RUN uv python install ${PYTHON_VERSION} && uv tool install ruff@${RUFF_VERSION}

# Bake the line's locked dependencies AND its build backend (one full sync, so the
# per-task editable install of the project later works offline from the cache).
COPY --from=line . /tmp/line/
RUN cd /tmp/line && uv sync --frozen --all-groups --python ${PYTHON_VERSION} \
 && rm -rf /tmp/line && chmod -R a+rX /opt

# The agent runs unprivileged; everything after this is offline.
RUN useradd -m -u 1000 agent 2>/dev/null || useradd -m agent
ENV UV_OFFLINE=1 \
    UV_FROZEN=1 \
    PI_CODING_AGENT_DIR=/home/agent/.pi/agent \
    HOME=/home/agent \
    GIT_AUTHOR_NAME=specfactory-agent GIT_AUTHOR_EMAIL=agent@specfactory.invalid \
    GIT_COMMITTER_NAME=specfactory-agent GIT_COMMITTER_EMAIL=agent@specfactory.invalid
# pi's models.json is mounted read-only at run time (rendered from specfactory.toml),
# so changing models never requires rebuilding the image.
RUN mkdir -p /home/agent/.pi/agent && chown -R 1000 /home/agent /opt/venv /opt/uv-cache
USER 1000
WORKDIR /workspace
