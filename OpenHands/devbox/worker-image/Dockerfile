# Fleet worker image: the agent server plus preinstalled ACP adapters.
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
    && npm cache clean --force
USER openhands
