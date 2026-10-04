# Fleet worker image: the agent server plus preinstalled ACP adapters (Claude, Codex, OpenCode),
# and the Claude Code CLI, which claude-tier workers run directly (fleet/claude_worker.py).
# The base image fetches adapters with npx at conversation start, which cannot
# run in a worker: /home/openhands is a noexec tmpfs. Pin exact versions.
FROM ghcr.io/openhands/agent-canvas:1.17.0
USER root
# The base image ships /usr/local/bin/{claude-agent-acp,codex-acp} as shims that
# exec into /acp-node/bin, populated by npx at conversation start (the mechanism
# this image exists to avoid). Remove them first so npm's global install can
# place the real, pinned binaries at the same path without an EEXIST conflict.
RUN rm -f /usr/local/bin/claude-agent-acp /usr/local/bin/codex-acp \
    && npm install -g --no-audit --no-fund \
        @agentclientprotocol/claude-agent-acp@0.81.1 \
        @agentclientprotocol/codex-acp@1.13.1 \
        opencode-ai@1.18.29 \
        @anthropic-ai/claude-code@2.1.289 \
    && npm cache clean --force
# OpenCode drives the local model over ACP (`opencode acp`). Its provider points
# at Headroom on docker0, the same endpoint the CodeAct agent used. The npm
# package's postinstall fetches the platform binary, so scripts must run.
# /etc/opencode is OpenCode's managed directory and overrides inline worker
# configuration. Keep scanner defaults in the explicit config path instead.
COPY opencode.json /etc/fleet/opencode.json
ENV OPENCODE_CONFIG=/etc/fleet/opencode.json
USER openhands
