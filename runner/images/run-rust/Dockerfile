# General run image for `vapula run` (docs/compute-offload.md, "Images"):
# Rust, for repositories that build and test with cargo, including GUI and
# game crates (Bevy, winit, cpal, gilrs) that link system libraries on Linux.
# A repository names this image in .vapula/run.toml; it does not supply its
# own Dockerfile. Pin exact versions; the base is pinned by tag and digest.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
# gcc and the C library headers for build scripts and linking; pkg-config and
# the -dev packages that common Linux GUI, audio and input crates link
# against: alsa-sys (libasound2-dev), libudev-sys (libudev-dev), wayland-sys
# (libwayland-dev), xkbcommon (libxkbcommon-dev) and x11 (libx11-dev). g++ is
# for crates and build scripts that compile C++.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl g++ gcc git jq libc6-dev make pkg-config procps \
        unzip xz-utils \
        libasound2-dev libudev-dev libwayland-dev libxkbcommon-dev libx11-dev \
    && rm -rf /var/lib/apt/lists/*
# CMake and Ninja, for C++ libraries a repository builds beside its crates.
# From the projects' own releases, pinned by version and SHA-256: Debian drops
# a package version when it has a newer one, and a pin on it would then stop
# every host from building this image. CMake stays on 3.31, the series of
# Debian 13, because CMake 4 refuses projects written for CMake before 3.5.
# Its manuals and graphical front end are left out. Bump version and hash
# together.
ARG CMAKE_VERSION=3.31.12
ARG CMAKE_SHA256=0dc2e9a6860f06bf10bd8fadc03e35d9eeb4df46e33763a7e480e987758f385c
ARG NINJA_VERSION=1.13.2
ARG NINJA_SHA256=5749cbc4e668273514150a80e387a957f933c6ed3f5f11e03fb30955e2bbead6
RUN curl -fsSL -o /tmp/cmake.tar.gz \
        "https://github.com/Kitware/CMake/releases/download/v${CMAKE_VERSION}/cmake-${CMAKE_VERSION}-linux-x86_64.tar.gz" \
    && curl -fsSL -o /tmp/ninja.zip \
        "https://github.com/ninja-build/ninja/releases/download/v${NINJA_VERSION}/ninja-linux.zip" \
    && echo "${CMAKE_SHA256}  /tmp/cmake.tar.gz" | sha256sum -c - \
    && echo "${NINJA_SHA256}  /tmp/ninja.zip" | sha256sum -c - \
    && tar -xzf /tmp/cmake.tar.gz -C /usr/local --strip-components=1 --no-same-owner \
        --exclude='*/doc' --exclude='*/man' --exclude='*/bin/cmake-gui' \
        --exclude='*/bin/ccmake' --exclude='*/share/applications' --exclude='*/share/icons' \
    && unzip -q /tmp/ninja.zip -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/ninja \
    && rm -f /tmp/cmake.tar.gz /tmp/ninja.zip \
    && cmake --version && ninja --version && g++ --version
# rustup itself, pinned by version and SHA-256 (the .sha256 file published
# beside rustup-init). Each repository pins its own toolchain in
# rust-toolchain.toml, so the image carries rustup and no toolchain: rustup
# installs the toolchain a repository names on first use, into RUSTUP_HOME.
# The rustup binary and its proxies (cargo, rustc, clippy-driver, ...) live in
# /usr/local/bin, outside the worker home, because a run mounts an empty tmpfs
# over /home/worker. RUSTUP_HOME and CARGO_HOME are in the home so that a
# repository's [cache] volumes keep toolchains and downloaded crates between
# runs (see the ENV below). Bump the version and hash together.
ARG RUSTUP_VERSION=1.29.4
ARG RUSTUP_SHA256=dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13
RUN curl -fsSL -o /tmp/rustup-init \
        "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/x86_64-unknown-linux-gnu/rustup-init" \
    && echo "${RUSTUP_SHA256}  /tmp/rustup-init" | sha256sum -c - \
    && chmod 0755 /tmp/rustup-init \
    && CARGO_HOME=/tmp/cargo RUSTUP_HOME=/tmp/rustup /tmp/rustup-init -y \
        --no-modify-path --profile minimal --default-toolchain none \
    && cp -a /tmp/cargo/bin/. /usr/local/bin/ \
    && rm -rf /tmp/rustup-init /tmp/cargo /tmp/rustup \
    && rustup --version
# The fallback toolchain for a repository with no rust-toolchain.toml of its
# own: rustup looks for one in the working directory and each parent, so
# /workspace's own file wins and this one at / is used only when there is
# none. Keep it on a recent stable release.
COPY rust-toolchain.toml /rust-toolchain.toml
# The worker user. The runner starts every container with the fleet's
# hardening: --user 10001:1000, all capabilities dropped, and a tmpfs at
# /home/worker owned by 10001:10001. Keep the IDs the same as the other run
# images and controller/worker-image/Dockerfile. The cache directories exist
# and belong to worker so a named cache volume mounted there (run.toml
# [cache]) starts out writable.
RUN groupadd --gid 10001 worker \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/bash worker \
    && install -d -o worker -g worker /workspace ~worker/.cache \
        ~worker/.rustup ~worker/.cargo \
    && git config --system --add safe.directory '*'
# RUSTUP_HOME and CARGO_HOME are left unset, so rustup and cargo use their
# defaults in the worker's home, ~/.rustup and ~/.cargo.
# RUSTUP_AUTO_INSTALL=1: install a missing toolchain named by
# rust-toolchain.toml when cargo or rustc first runs (rustup's default, made
# explicit). CARGO_TERM_COLOR=never keeps streamed logs plain.
ENV RUSTUP_AUTO_INSTALL=1 \
    CARGO_TERM_COLOR=never \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
USER 10001:1000
WORKDIR /workspace
CMD ["bash"]
