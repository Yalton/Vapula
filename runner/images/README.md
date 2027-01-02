# Run images

General images for `vapula run` (see `docs/compute-offload.md`, "Images"),
one per toolchain. A repository names one of them in `.vapula/run.toml`; it
does not supply its own Dockerfile.

| Image | Contents |
|---|---|
| `run-dotnet8` | .NET 8 SDK 8.0.428 on Debian 12 |
| `run-godot47` | Godot 4.7-stable .NET ("mono") build for headless use, .NET 8 SDK 8.0.428, on Debian 12 |
| `run-python` | Python 3.13 on Debian 13, with uv, pytest, pytest-xdist, ffmpeg, libsm6 and libice6 |
| `run-go` | Go 1.26.12 on Debian 13, with gcc for `go test -race`; `GOTOOLCHAIN=local`, module and build caches in the worker home |
| `run-rust` | rustup 1.29.4 on Debian 13, no toolchain baked in; gcc, g++, CMake 3.31.12, Ninja 1.13.2, pkg-config, git, and libasound2-dev, libudev-dev, libwayland-dev, libxkbcommon-dev, libx11-dev for Bevy, winit, cpal and gilrs; label `rust` |

All five are x86_64 only.

### Rust

`run-rust` carries rustup and no toolchain. A repository pins its toolchain
in `rust-toolchain.toml`, and rustup installs it the first time `cargo` or
`rustc` runs (`RUSTUP_AUTO_INSTALL=1`). A repository with no such file gets
the image's fallback, `/rust-toolchain.toml` (stable 1.101.0 with clippy and
rustfmt), because rustup looks in the working directory's parents too.

The toolchain and cargo's downloads land in the worker home, a 1 GiB tmpfs,
so a repository should keep them in cache volumes, and its build directory in
a warm slot (bounded by the host's slot cap, 5 GB by default):

```toml
image    = "run-rust:local"
requires = ["rust"]

[cache]
rustup = "/home/worker/.rustup"
cargo  = "/home/worker/.cargo"

[warm]
paths = ["target"]
```

The runner stops a run whose warm slot grows past the cap (exit 70, "the
warm slot passed the ...-byte limit"). A large workspace, such as a Bevy game
whose tests and clippy leave 8 to 12 GB in `target/`, asks for more with
`max_size = "14g"` under `[warm]`. That takes effect only on hosts whose
configuration names the repository in `warm_repository_max_bytes`; on any
other host the run starts with an empty `target/` and says why. Measured
2026-12-29 for one such game on 4 cores: the full check took 59 minutes from
an empty `target/` and 40 minutes from the kept one, of which 37 minutes were
the tests themselves. A slot serves one working tree on one host.

The image also has g++, CMake and Ninja, for C++ code that a build script or
the repository compiles.

Cache volumes and warm slots together count against the host's
`warm_budget_bytes` and are pruned least recently used first, and after 14
days unused. A Bevy toolchain with clippy and rustfmt takes about 1.5 GB in
`~/.rustup` and its crates about 0.5 GB in `~/.cargo`, so a host with a 2 GB
budget keeps little else.

## The user

Every image has the user `worker`, UID 10001, with home `/home/worker` and
working directory `/workspace`, and runs as `10001:1000` by default. These
are the IDs of the fleet worker image (`controller/worker-image/Dockerfile`),
so the runner can start a run container with the fleet's hardening flags
(`controller/fleet/isolation.py`, `_hardening_args`) unchanged:
`--user 10001:1000`, `--cap-drop ALL`, `no-new-privileges`, and a tmpfs at
`/home/worker` owned by `10001:10001`. Do not change the IDs in one image
only.

The cache directories a repository is likely to name under `[cache]`
(`/home/worker/.nuget/packages`, `/home/worker/.cache/pip`,
`/home/worker/.cache/uv`, `/home/worker/.cache/go-build`, `/home/worker/go/pkg/mod`) exist in the image and belong to `worker`, so a
new named volume mounted directly there starts owned by `worker`. That
alone is not enough for parent directories under the `/home/worker` tmpfs
(which Docker would create root-owned when mounting a nested cache path) or
for cache paths the image does not pre-create: the runner handles both in
`runner/vapula_runner/execute.py` via `_cache_mounts` (giving intermediate
directories under `/home/worker` their own `worker`-owned tmpfs) and
`volume_init_argv` (running a one-off `chown` container on a new volume).

## Build

Each image builds from its own directory; nothing outside it is read.
`REGISTRY` is the Gitea registry path the controller's image allowlist
names, for example `gitea.example/fleet`.

```sh
REGISTRY=gitea.example/fleet
docker build -t "$REGISTRY/run-dotnet8:latest" runner/images/run-dotnet8
docker build -t "$REGISTRY/run-godot47:latest" runner/images/run-godot47
docker build -t "$REGISTRY/run-python:latest"  runner/images/run-python
docker build -t "$REGISTRY/run-go:latest"      runner/images/run-go
docker build -t "$REGISTRY/run-rust:latest"    runner/images/run-rust
```

## Check

Run each image the way the runner will before pushing it:

```sh
docker run --rm --user 10001:1000 --cap-drop ALL "$REGISTRY/run-dotnet8:latest" dotnet --version
docker run --rm --user 10001:1000 --cap-drop ALL --read-only --tmpfs /home/worker:uid=10001,gid=10001 --tmpfs /tmp "$REGISTRY/run-dotnet8:latest" dotnet workload --info
docker run --rm --user 10001:1000 --cap-drop ALL "$REGISTRY/run-godot47:latest" godot --headless --version
docker run --rm --user 10001:1000 --cap-drop ALL "$REGISTRY/run-python:latest"  python3 --version
docker run --rm --user 10001:1000 --cap-drop ALL "$REGISTRY/run-go:latest"      go version
docker run --rm --user 10001:1000 --cap-drop ALL "$REGISTRY/run-rust:latest"    sh -c "rustup --version && cmake --version && ninja --version && g++ --version"
```

Expected: `8.0.428`, no `verifying workloads` warning from `dotnet workload --info` (silenced via `DOTNET_SKIP_WORKLOAD_INTEGRITY_CHECK=1` for read-only non-root containers), `4.7.stable.mono.official.5b4e0cb0f`, `Python 3.13.x`.

## Push

```sh
docker login "${REGISTRY%%/*}"
docker push "$REGISTRY/run-dotnet8:latest"
docker push "$REGISTRY/run-godot47:latest"
docker push "$REGISTRY/run-python:latest"
docker push "$REGISTRY/run-go:latest"
docker push "$REGISTRY/run-rust:latest"
```

A pool host pulls an image the first time a run names it. After pushing a
rebuilt image, pull it on each pool host, or the host keeps running its
cached copy.

## Changing a version

Every download is pinned: base images by tag and digest, Godot by version
and SHA-256, Python packages by exact version. Change the tag, URL and hash
together.

- **Base digest:** `docker pull IMAGE:TAG`, then
  `docker image inspect IMAGE:TAG --format '{{.RepoDigests}}'`.
- **Godot:** the SHA-256 is the `digest` GitHub lists for the release asset
  (`https://api.github.com/repos/godotengine/godot/releases/tags/4.7-stable`).
  `run-godot47` stays on 4.7-stable rather than a later 4.7 patch because a
  project's `.csproj` names `Godot.NET.Sdk/4.7.0`, and the engine must be the
  same build as its GodotSharp assemblies. A project on another Godot version
  needs another image.
- `run-godot47/nuget-godot.config` registers the NuGet packages inside the
  Godot archive as a machine-wide source, so `dotnet restore` of a Godot
  project finds `Godot.NET.Sdk` without the network. Packages a project adds
  beyond those still come from nuget.org or a `[cache]` volume.
