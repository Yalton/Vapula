# General run image for `vapula run` (docs/compute-offload.md, "Images"):
# Python, for repositories that test with pytest or unittest. A repository
# names this image in .vapula/run.toml; it does not supply its own Dockerfile.
# Pin exact versions; the base is pinned by tag and digest, and is the same
# Python base as the fleet worker image (controller/worker-image/Dockerfile).
FROM python:3.13-slim-trixie@sha256:3dd7cc108ec1493442514f5c2a871af6af0ec31d768ff6e378a93340c3b3db5f
# build-essential, so a dependency without a wheel can compile. ffmpeg (with
# ffprobe), because media test fixtures call it (SlopSuite chef/render, vap-oho0).
# libsm6 and libice6, because Blender 4.5 needs libSM.so.6 and libICE.so.6 (vap-ue840).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash build-essential ca-certificates curl ffmpeg git jq libice6 libsm6 procps unzip xz-utils \
    && rm -rf /var/lib/apt/lists/*
# The same uv and pytest as the fleet worker image. A project's own
# dependencies are installed by its run command.
RUN pip install --no-cache-dir uv==0.12.23 pytest==9.1.1 pytest-xdist==3.8.0
# The worker user. The runner starts every container with the fleet's
# hardening (controller/fleet/isolation.py, _hardening_args): --user 10001:1000,
# all capabilities dropped, and a tmpfs at /home/worker owned by 10001:10001.
# Keep the IDs the same as controller/worker-image/Dockerfile.
# ~/.cache exists and belongs to worker so a named cache volume mounted
# under it (run.toml [cache]) starts out writable by UID 10001.
RUN groupadd --gid 10001 worker \
    && useradd --uid 10001 --gid 10001 --home-dir /home/worker --create-home \
        --shell /bin/bash worker \
    && install -d -o worker -g worker /workspace /home/worker/.cache \
        /home/worker/.cache/pip /home/worker/.cache/uv \
    && git config --system --add safe.directory '*'
# UID 10001 cannot write to the system site-packages, so a bare `pip install`
# goes to ~/.local; put its scripts on PATH.
ENV PATH=/home/worker/.local/bin:$PATH \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
USER 10001:1000
WORKDIR /workspace
CMD ["bash"]
