# General run image for `vapula run` (docs/compute-offload.md, "Images"):
# Godot 4.7 .NET ("mono") for headless use, with the .NET 8 SDK it builds C#
# projects with. A repository names this image in .vapula/run.toml; it does
# not supply its own Dockerfile. Pin exact versions; the base is pinned by tag
# and digest. The SDK image already carries git, curl and wget.
FROM mcr.microsoft.com/dotnet/sdk:8.0.428-bookworm-slim@sha256:1b955f179b02df4f0eb5fadedaa898cbe44d620a64aab52eec72c8e91d1355b5
# Godot tries to load libfontconfig at start even with --headless and prints
# an error line on every start without it. The X, GL and audio libraries are
# only loaded with a display or sound driver, and --headless selects none.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates git-lfs jq libfontconfig1 nodejs procps python3 python3-yaml rsync unzip xz-utils zip \
    && rm -rf /var/lib/apt/lists/*
# Godot, the official .NET build. 4.7-stable exactly, not a later 4.7 patch:
# a project's .csproj names Godot.NET.Sdk/4.7.0, and the engine and its
# GodotSharp assemblies must be the same build. The binary needs the
# GodotSharp directory beside it, so the whole archive lives in /opt/godot and
# /usr/local/bin/godot links to the binary (Godot finds GodotSharp through
# /proc/self/exe, which follows the link). The checksum is the one GitHub
# publishes for the release asset; it matches the release's SHA512-SUMS.txt.
# Bump the version, URL and hash together.
RUN curl -fsSL -o /tmp/godot.zip \
        https://github.com/godotengine/godot/releases/download/4.7-stable/Godot_v4.7-stable_mono_linux_x86_64.zip \
    && echo "69e855001e34b108eb8124ff1eae8445026b2a30a83b6e6314f705ae963d0fe1  /tmp/godot.zip" \
        | sha256sum -c - \
    && unzip -q /tmp/godot.zip -d /tmp/godot \
    && mv /tmp/godot/Godot_v4.7-stable_mono_linux_x86_64 /opt/godot \
    && chmod -R a+rX /opt/godot \
    && chmod 0755 /opt/godot/Godot_v4.7-stable_mono_linux.x86_64 \
    && ln -s /opt/godot/Godot_v4.7-stable_mono_linux.x86_64 /usr/local/bin/godot \
    && rm -rf /tmp/godot /tmp/godot.zip
# The Godot.NET.Sdk, GodotSharp and GodotSharpEditor packages ship inside the
# archive. The editor normally registers that folder as a NuGet source in the
# user's NuGet.Config on first start; $HOME is an empty tmpfs here, so register
# it machine-wide instead. `dotnet restore` then finds the 4.7.0 packages
# without the network.
COPY nuget-godot.config /etc/opt/NuGet/Config/godot.config
# The worker user. The runner starts every container with the fleet's
# hardening (controller/fleet/isolation.py, _hardening_args): --user 10001:1000,
# all capabilities dropped, and a tmpfs at /home/worker owned by 10001:10001.
# Keep the IDs the same as controller/worker-image/Dockerfile.
# ~/.nuget/packages exists and belongs to worker so a named cache volume
# mounted there (run.toml [cache]) starts out writable by UID 10001.
RUN groupadd --gid 10001 worker \
    && useradd --uid 10001 --gid 10001 --home-dir /home/worker --create-home \
        --shell /bin/bash worker \
    && install -d -o worker -g worker /workspace /home/worker/.nuget \
        /home/worker/.nuget/packages \
    && git config --system --add safe.directory '*' \
    && git lfs install --system
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_SKIP_WORKLOAD_INTEGRITY_CHECK=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
USER 10001:1000
WORKDIR /workspace
CMD ["bash"]
