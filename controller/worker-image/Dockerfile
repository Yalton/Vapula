# Fleet worker and verifier image: Python, Node, Rust, Go, git, and the two agent CLIs the
# fleet runs directly. OpenCode serves the local and codex tiers
# (fleet/opencode_worker.py, vapula/opencode_runtime.py); the Claude Code CLI
# serves the claude tier (fleet/claude_worker.py), with the Serena, Playwright
# and Eyesol8 MCP servers it starts (claude_worker.MCP_SERVERS). Verifiers run the project's
# own command (default `python -m unittest discover -s tests -v`) in it with no
# network, so everything a check needs must already be here. Pin exact versions;
# bases are pinned by digest.
#
# Node comes from the official image rather than Debian, whose nodejs lags;
# Python is the official image so `python` exists and pip installs work without
# --break-system-packages.
FROM node:22-trixie-slim@sha256:b26b04c123d9ff8ab646ceb18b9d75a1173acf64b9a401094b906d27b29338d4 AS node
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS dotnet

FROM python:3.13-slim-trixie@sha256:3dd7cc108ec1493442514f5c2a871af6af0ec31d768ff6e378a93340c3b3db5f
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
RUN ln -sf /usr/share/dotnet/dotnet /usr/local/bin/dotnet
ENV DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
# ripgrep on PATH stops OpenCode from downloading its own at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash build-essential ca-certificates curl ffmpeg git jq less libasound2-dev libicu76 \
        libudev-dev libwayland-dev libxkbcommon-dev openssh-client pkg-config \
        procps ripgrep unzip wget xz-utils \
    && rm -rf /var/lib/apt/lists/*
# pytest-xdist, so a slow suite can verify in parallel (pytest -n).
RUN pip install --no-cache-dir uv==0.12.23 pytest==9.1.1 pytest-xdist==3.8.0
# Python packages project checks import in the offline verifier: Vapula's own
# suite (vapula-requirements.txt) and Go/YAML manifest checks.
RUN pip install --no-cache-dir httpx==0.28.1 PyYAML==6.0.3 Pillow==12.3.0 jsonschema==4.26.0
# Rust, so a Rust task neither downloads a toolchain per attempt nor fails in
# the offline verifier. The toolchain is read-only under /usr/local; CARGO_HOME
# (crates, the registry index, `cargo install`) is set below to the checkout's
# tool cache, which fleet/recovery.py excludes from Git, so the crates a
# worker downloads reach the verifier and are never committed.
ENV RUSTUP_HOME=/usr/local/rustup \
    PATH=/usr/local/cargo/bin:$PATH
RUN curl -fsSL -o /tmp/rustup-init \
        https://static.rust-lang.org/rustup/archive/1.29.1/x86_64-unknown-linux-gnu/rustup-init \
    && echo "dda7234360b7f578ca8b0ddcb80145646fa61a67c1720a5abc7051b35c9fcb71  /tmp/rustup-init" \
        | sha256sum -c - \
    && chmod +x /tmp/rustup-init \
    && CARGO_HOME=/usr/local/cargo /tmp/rustup-init -y --no-modify-path --profile minimal \
        --default-toolchain 1.99.0 --component clippy,rustfmt \
    && rm /tmp/rustup-init \
    && chmod -R a+rX /usr/local/rustup /usr/local/cargo
# Go toolchain for Go repositories (gofmt, go vet, go test).
# GOTOOLCHAIN=local stops a go.mod `toolchain` line from downloading another
# Go in the offline verifier; build and module caches live under $HOME.
ENV PATH=/usr/local/go/bin:$PATH \
    GOTOOLCHAIN=local
RUN curl -fsSL -o /tmp/go.tgz https://go.dev/dl/go1.27.5.linux-amd64.tar.gz \
    && echo "174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91  /tmp/go.tgz" \
        | sha256sum -c - \
    && tar -C /usr/local -xzf /tmp/go.tgz \
    && rm /tmp/go.tgz
# The Docker CLI and its Compose plugin, without a daemon or a socket: a
# verify command such as `docker compose config -q` checks a compose file
# offline, and yalt/orchestrator's did that and failed with "docker: not
# found". A worker has no Docker socket, so it cannot run containers.
# docker.com publishes no checksum for the static archive; the pin is the
# hash of the archive as downloaded. Bump each version and hash together.
RUN curl -fsSL -o /tmp/docker.tgz https://download.docker.com/linux/static/stable/x86_64/docker-29.10.2.tgz \
    && echo "6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9  /tmp/docker.tgz" \
        | sha256sum -c - \
    && tar -C /tmp -xzf /tmp/docker.tgz docker/docker \
    && install -m 0755 /tmp/docker/docker /usr/local/bin/docker \
    && rm -rf /tmp/docker.tgz /tmp/docker \
    && install -d /usr/local/lib/docker/cli-plugins \
    && curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
        https://github.com/docker/compose/releases/download/v5.8.1/docker-compose-linux-x86_64 \
    && echo "cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359  /usr/local/lib/docker/cli-plugins/docker-compose" \
        | sha256sum -c - \
    && chmod 0755 /usr/local/lib/docker/cli-plugins/docker-compose \
    && docker compose version
# Java and Groovy, so a repository whose tests run Groovy scripts (Jenkins
# pipeline tests in homelab-ops, for example) can verify offline: those tests
# fall back to `docker run groovy`, and a worker has no Docker daemon. The
# Groovy archive comes from Maven Central, which keeps every release; its hash
# matches the .sha256 Apache publishes for the same release. groovy finds Java
# only through JAVA_HOME or javac, and the headless JRE has no javac.
ENV JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /tmp/groovy.zip \
        https://repo1.maven.org/maven2/org/apache/groovy/groovy-binary/4.0.34/groovy-binary-4.0.34.zip \
    && echo "38c7fd08165b8e9fd756ce6301813de1a99b06dff32086fb55a56eb72c7472fa  /tmp/groovy.zip" \
        | sha256sum -c - \
    && unzip -q /tmp/groovy.zip -d /opt \
    && ln -s /opt/groovy-4.0.34/bin/groovy /usr/local/bin/groovy \
    && rm /tmp/groovy.zip \
    && groovy --version
# OpenCode 2.x from the upstream release (anomalyco/opencode), checked by
# SHA-256. `opencode acp` in 1.18.29 and 1.19.6 (the newest on npm) spins a
# CPU and grows its heap from the moment it starts, with no input at all, and
# the kernel OOM-killed workers at 4 and 8 GB (vap-tilr); 2.5.1 idles at a few
# percent and a flat ~300 MB. Bump the version and hash together.
ARG OPENCODE_CLI_VERSION=2.5.1
ARG OPENCODE_CLI_SHA256=44fb9fb3de611c98ea42a1f5b5fc016952044f69afafd392b86f867b64291def
RUN curl -fsSL -o /tmp/opencode.tgz \
        https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_CLI_VERSION}/opencode-linux-x64.tar.gz \
    && echo "${OPENCODE_CLI_SHA256}  /tmp/opencode.tgz" | sha256sum -c - \
    && tar -xzf /tmp/opencode.tgz -C /usr/local/bin opencode \
    && chmod 0755 /usr/local/bin/opencode \
    && rm /tmp/opencode.tgz
# The plugin package seeded below (opencode-seed-deps); npm has no 2.x build.
ARG OPENCODE_VERSION=1.18.29
RUN npm install -g --no-audit --no-fund \
        @anthropic-ai/claude-code@2.1.289 \
        @playwright/mcp@0.0.83 \
        likec4@1.60.0 \
    && npm cache clean --force
# MCP servers for both agent CLIs: OpenCode workers (fleet/opencode_config.py
# mcp_servers()) and Claude Code workers (claude_worker.MCP_SERVERS).
# $HOME is an empty tmpfs at run time and verifiers have no network, so their
# state and caches live in the image: Serena's config and per-project data in
# SERENA_HOME, the pyright that Serena starts through uvx (pinned by
# serena-agent 1.7.0) in UV_CACHE_DIR, and Chrome for Testing in
# PLAYWRIGHT_BROWSERS_PATH. Other language servers download on first use.
ENV SERENA_HOME=/opt/serena \
    UV_CACHE_DIR=/opt/uv-cache \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
# Serena as a uv tool on the image's Python, with `serena` on PATH, so starting
# it fetches nothing (the image smoke starts it with no network).
RUN UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
        uv tool install --python /usr/local/bin/python3.13 serena-agent==1.7.0 \
    && uvx -p 3.13 --from pyright==1.1.403 pyright --version
COPY serena_config.yml /opt/serena/serena_config.yml
# Eyesol8 runs GUI programs in a private headless display for screenshots and
# input. Only its Xvfb backend works here (no GPU, no capabilities): programs
# render in software through Mesa's llvmpipe. deploy.sh puts its source, at a
# pinned commit, in the build context; its uv.lock pins the dependencies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb libgl1-mesa-dri libglx-mesa0 libegl-mesa0 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 1777 /tmp/.X11-unix
COPY eyesol8 /tmp/eyesol8
RUN uv export --project /tmp/eyesol8 --frozen --no-dev --no-hashes --no-emit-project \
        -o /tmp/eyesol8-constraints.txt \
    && UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
        uv tool install --python /usr/local/bin/python3.13 \
        --constraints /tmp/eyesol8-constraints.txt /tmp/eyesol8 \
    && rm -rf /tmp/eyesol8 /tmp/eyesol8-constraints.txt
# Godot, the official standard (non-.NET) build, so a worker can run and test
# GDScript games under Eyesol8. On Xvfb it needs --rendering-driver opengl3
# (llvmpipe has no Vulkan). The X libraries are the ones it loads at start.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libxcursor1 libxinerama1 libxrandr2 libxi6 libfontconfig1 \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /tmp/godot.zip \
        https://github.com/godotengine/godot/releases/download/4.6.3-stable/Godot_v4.6.3-stable_linux.x86_64.zip \
    && echo "d0bc2113065e481c9c2c2b2c37daa4e8be3fe9e27f0ab9ab0b6096e9a37907f3  /tmp/godot.zip" \
        | sha256sum -c - \
    && unzip -q /tmp/godot.zip -d /tmp/godot \
    && install -m 0755 /tmp/godot/Godot_v4.6.3-stable_linux.x86_64 /usr/local/bin/godot \
    && rm -rf /tmp/godot /tmp/godot.zip
# Google Antigravity's agy CLI, the official build at a pinned version: the
# install script (antigravity.google/cli/install.sh) reads the manifest at
# antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json,
# which names this tarball and its SHA-512. Bump the version, URL and hash
# together. deploy.sh copies this binary to the host for the usage poll.
# AGY_CLI_DISABLE_AUTO_UPDATE keeps it from replacing itself.
# Optional: when the download or its check fails, the image is built without agy
# (and Antigravity stays unavailable), so an install that never uses Antigravity
# does not depend on Google being reachable. A hash mismatch installs nothing.
RUN if curl -fsSL --retry 2 -o /tmp/agy.tar.gz \
        https://storage.googleapis.com/antigravity-public/antigravity-cli/1.4.12-4768735748292608/linux-x64/cli_linux_x64.tar.gz \
    && echo "ea01c73b772187bca928852cf96235f0d846d6da5ebdac188b9ae719597465737f325540d483ee5f3f62d151029001713344972a187ddfb98cc7b97f7204b7f4  /tmp/agy.tar.gz" \
        | sha512sum -c - \
    && mkdir /tmp/agy && tar -xzf /tmp/agy.tar.gz -C /tmp/agy \
    && install -m 0755 "$(find /tmp/agy -type f -name antigravity | head -n 1)" /usr/local/bin/agy; \
    then echo "agy installed"; \
    else rm -f /usr/local/bin/agy; echo "warning: agy not installed; Antigravity is unavailable in this image" >&2; fi \
    && rm -rf /tmp/agy /tmp/agy.tar.gz
# A newer official agy for the page's Gemini sign-in only (vap-mcxm): the jobs'
# agy above has no `login` command, and `agy-login login --no-browser` prints
# the Google sign-in link and reads the code back. Jobs never run it. Same
# manifest, same rules; optional the same way.
RUN if curl -fsSL --retry 2 -o /tmp/agy-login.tar.gz \
        https://storage.googleapis.com/antigravity-public/antigravity-cli/1.6.5-6320729260687360/linux-x64/cli_linux_x64.tar.gz \
    && echo "3b9749fb83e1b10b22aa168449467d417b216a1dac595d574453f86c7f8022c46004381f9d5bf8898b44dd5bbc6cbacc9abc3c4b338dbcafb02f4962f36bb1f8  /tmp/agy-login.tar.gz" \
        | sha512sum -c - \
    && mkdir /tmp/agy-login && tar -xzf /tmp/agy-login.tar.gz -C /tmp/agy-login \
    && install -m 0755 "$(find /tmp/agy-login -type f -name antigravity | head -n 1)" /usr/local/bin/agy-login; \
    then echo "agy-login installed"; \
    else rm -f /usr/local/bin/agy-login; echo "warning: agy-login not installed; the page cannot sign Gemini in" >&2; fi \
    && rm -rf /tmp/agy-login /tmp/agy-login.tar.gz
# Playwright MCP (installed with the agent CLIs above): its headless Chromium
# and system libraries, installed by the Playwright copy it bundles so the
# browser build matches.
RUN node /usr/local/lib/node_modules/@playwright/mcp/node_modules/playwright/cli.js \
        install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
# The worker user. fleet/isolation.py runs every container as 10001:1000 with
# a tmpfs at /home/worker (WORKER_HOME) owned by 10001:10001; keep the IDs.
# vapulad (go/internal/harnesses/worker_container.go) runs its containers as
# the host user instead, so SERENA_HOME and UV_CACHE_DIR are writable by any
# user: a verify command that runs uv failed on the cache otherwise (vap-rhbw).
# Each container writes into its own layer, so jobs never share these writes.
# /home/openhands, the home's name before it was renamed, links here: a
# controller deployed before the rename mounts its tmpfs and skills there.
RUN groupadd --gid 10001 worker \
    && useradd --uid 10001 --gid 10001 --home-dir /home/worker --create-home \
        --shell /bin/bash worker \
    && ln -s worker /home/openhands \
    && install -d -o worker -g worker /workspace \
    && chown -R worker:worker /opt/serena /opt/uv-cache \
    && chmod -R a+rwX /opt/serena /opt/uv-cache
# /etc/opencode is OpenCode's managed directory and overrides inline worker
# configuration. Keep scanner defaults in the explicit config path instead.
# Its provider is a placeholder on an unresolvable .invalid host: every worker
# start passes OPENCODE_CONFIG_CONTENT (fleet/opencode_config.py) with the
# install's FLEET_OPENCODE_BASE_URL or the agent's endpoint, which overrides it.
COPY opencode.json /etc/fleet/opencode.json
# OpenCode installs @opencode-ai/plugin@<its version> into each config
# directory at startup and, when any plugin is configured (a repository's
# .opencode/plugins), holds every request until that finishes: minutes in a
# worker, never with no network. opencode-seed-deps (run by the worker start,
# fleet/opencode_docker.py SERVE_COMMAND) links this install in instead.
RUN mkdir /opt/opencode-deps && cd /opt/opencode-deps \
    && printf '{"name":"opencode-deps","private":true}\n' > package.json \
    && npm install --no-audit --no-fund --ignore-scripts --save-exact \
        @opencode-ai/plugin@${OPENCODE_VERSION} \
    && npm cache clean --force \
    && chmod -R a+rX /opt/opencode-deps
COPY opencode-seed-deps /usr/local/bin/opencode-seed-deps
RUN chmod 0755 /usr/local/bin/opencode-seed-deps
COPY vapula /usr/local/bin/vapula
RUN chmod 0755 /usr/local/bin/vapula
COPY arc-src /tmp/arc-src
RUN if [ -f /tmp/arc-src/go.mod ]; then \
        cd /tmp/arc-src && CGO_ENABLED=0 GOOS=linux /usr/local/go/bin/go build -trimpath -ldflags="-s -w" -o /usr/local/bin/arc ./cmd/arc; \
    else \
        echo "note: arc-src not staged; arc CLI omitted from worker image" >&2; \
    fi \
    && rm -rf /tmp/arc-src /root/.cache /root/go
# A worker's HOME is /tmp (docker run --env HOME=/tmp, and uid 1000's passwd
# entry below). Vapula installs a repository's declared Python dependencies
# with pip --user (scheduler/worker_setup.go), whose console scripts land in
# /tmp/.local/bin; put it first so a verify command finds them (vap-bc06).
ENV PATH=/tmp/.local/bin:$PATH
ENV OPENCODE_CONFIG=/etc/fleet/opencode.json \
    AGY_CLI_DISABLE_AUTO_UPDATE=1 \
    CARGO_HOME=/workspace/.fleet-cache/cargo \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
# Ensure host UID 1000 has a valid /etc/passwd entry pointing to /tmp so
# Node.js os.userInfo() (used by likec4 and other CLIs) succeeds under --user 1000:1000.
RUN id -u 1000 >/dev/null 2>&1 || useradd -u 1000 -d /tmp -M -s /bin/bash runner
USER worker
WORKDIR /workspace
CMD ["bash"]
