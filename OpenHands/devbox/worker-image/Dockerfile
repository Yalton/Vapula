# Fleet worker and verifier image: Python, Node, git, and the two agent CLIs the
# fleet runs directly. OpenCode serves the local and codex tiers
# (fleet/opencode_worker.py, messenger/opencode_runtime.py); the Claude Code CLI
# serves the claude tier (fleet/claude_worker.py), with the Serena and Playwright
# MCP servers it starts (claude_worker.MCP_SERVERS). Verifiers run the project's
# own command (default `python -m unittest discover -s tests -v`) in it with no
# network, so everything a check needs must already be here. Pin exact versions;
# bases are pinned by digest.
#
# Node comes from the official image rather than Debian, whose nodejs lags;
# Python is the official image so `python` exists and pip installs work without
# --break-system-packages.
FROM node:22-trixie-slim@sha256:b26b04c123d9ff8ab646ceb18b9d75a1173acf64b9a401094b906d27b29338d4 AS node

FROM python:3.13-slim-trixie@sha256:3dd7cc108ec1493442514f5c2a871af6af0ec31d768ff6e378a93340c3b3db5f
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
# ripgrep on PATH stops OpenCode from downloading its own at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash build-essential ca-certificates curl git jq less openssh-client \
        procps ripgrep unzip wget xz-utils \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv==0.12.23 pytest==9.1.1
# The opencode-ai package's postinstall fetches the platform binary, so
# scripts must run.
RUN npm install -g --no-audit --no-fund \
        opencode-ai@1.18.29 \
        @anthropic-ai/claude-code@2.1.289 \
        @playwright/mcp@0.0.83 \
    && npm cache clean --force
# Playwright MCP's headless Chromium and its system libraries, installed by the
# Playwright copy it bundles so the browser build matches. Outside $HOME, which
# is an empty tmpfs in every worker.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN node /usr/local/lib/node_modules/@playwright/mcp/node_modules/playwright/cli.js \
        install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
# Serena as a uv tool on the image's Python, with `serena` on PATH, so starting
# it fetches nothing (the image smoke starts it with no network).
RUN UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin UV_NO_CACHE=1 \
        uv tool install --python /usr/local/bin/python3 serena-agent==1.7.0
# The worker user. fleet/isolation.py runs every container as 10001:1000 with
# a tmpfs at /home/openhands owned by 10001:10001; keep the name and IDs.
RUN groupadd --gid 10001 openhands \
    && useradd --uid 10001 --gid 10001 --home-dir /home/openhands --create-home \
        --shell /bin/bash openhands \
    && install -d -o openhands -g openhands /workspace /opt/fleet-serena
# Serena's home: its config and logs, and (by that config) every project's
# .serena data, which would otherwise be written into the checkout. Writable
# by the worker in the container's own disposable layer.
COPY --chown=openhands:openhands serena_config.yml /opt/fleet-serena/serena_config.yml
# /etc/opencode is OpenCode's managed directory and overrides inline worker
# configuration. Keep scanner defaults in the explicit config path instead.
# Its provider points at Headroom on docker0.
COPY opencode.json /etc/fleet/opencode.json
ENV OPENCODE_CONFIG=/etc/fleet/opencode.json \
    SERENA_HOME=/opt/fleet-serena \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
USER openhands
WORKDIR /workspace
CMD ["bash"]
