# General run image for `vapula run` (docs/compute-offload.md, "Images"):
# Go, for repositories that build and test with the go tool (go test -race
# needs cgo, and the base image ships gcc). A repository names this image in
# .vapula/run.toml; it does not supply its own Dockerfile.
# Pin exact versions; the base is pinned by tag and digest.
FROM golang:1.26.12-trixie@sha256:d4ca7b1da911392371dfaa6475e733b7a6426da36ab8d28ccc7b0899c8191cf9
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl git jq procps unzip xz-utils \
    && rm -rf /var/lib/apt/lists/*
# The worker user. The runner starts every container with the fleet's
# hardening: --user 10001:1000, all capabilities dropped, and a tmpfs at
# /home/worker owned by 10001:10001. Keep the IDs the same as the other run
# images and controller/worker-image/Dockerfile.
# Go keeps its module cache in $GOPATH (default ~/go) and its build cache in
# ~/.cache/go-build. The base image sets GOPATH=/go, which UID 10001 cannot
# write, so it is cleared below and Go falls back to the worker's home. The
# directories exist and belong to worker so a named cache volume mounted there
# (run.toml [cache]) starts out writable.
RUN groupadd --gid 10001 worker \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/bash worker \
    && install -d -o worker -g worker /workspace ~worker/.cache \
        ~worker/.cache/go-build ~worker/go ~worker/go/pkg/mod \
    && git config --system --add safe.directory '*'
# GOTOOLCHAIN=local: never download another toolchain mid-run; a go.mod asking
# for a newer Go fails clearly instead.
ENV GOPATH= \
    GOTOOLCHAIN=local \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
USER 10001:1000
WORKDIR /workspace
CMD ["bash"]
