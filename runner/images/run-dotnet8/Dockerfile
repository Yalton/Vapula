# General run image for `vapula run` (docs/compute-offload.md, "Images"): the
# .NET 8 SDK, for repositories that build and test with `dotnet`. A repository
# names this image in .vapula/run.toml; it does not supply its own Dockerfile.
# Pin exact versions; the base is pinned by tag and digest. The SDK image
# already carries git, curl and wget.
FROM mcr.microsoft.com/dotnet/sdk:8.0.428-bookworm-slim@sha256:1b955f179b02df4f0eb5fadedaa898cbe44d620a64aab52eec72c8e91d1355b5
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates git-lfs jq nodejs procps rsync unzip xz-utils zip \
    && rm -rf /var/lib/apt/lists/*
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
