"""What a run request may ask for: the request object a client sends, checked against the runner's configuration.

A request never supplies a docker flag, a mount, a network name or a volume
name; anything not named in _REQUEST_KEYS is refused. Split from server.py,
which serves the requests this module checks (docs/compute-offload.md, "Runner").
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Sequence

from . import execute as ex
from . import ticket as tickets
from . import warm as warmth

if TYPE_CHECKING:
    from .server import Config

_CACHE_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,40}")
_SIZE = re.compile(r"([1-9][0-9]*)([bkmg]?)")
_UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
_MAX_OUTPUT_PATTERNS = 64
_MAX_COMMAND_WORDS = 4096


def _size(text: str) -> int:
    number, unit = _SIZE.fullmatch(text).groups()
    return int(number) * _UNITS[unit]


def output_pattern(pattern: object) -> "re.Pattern[str]":
    """The expression for one declared output path, or ValueError.

    Paths are relative to the tree's top and use `/`. `*` and `?` match within
    one name, `**` matches any number of directories, and a pattern that
    matches a directory takes everything beneath it.
    """
    if not isinstance(pattern, str) or not pattern or len(pattern) > 1024 or "\0" in pattern or "\n" in pattern:
        raise ValueError("an output path must be a short, non-empty string")
    names = pattern.rstrip("/").split("/")
    if pattern.startswith("/") or any(name in ("", ".", "..") for name in names):
        raise ValueError(f"output path {pattern!r} must be relative and stay inside the tree")
    expression = ""
    for index, name in enumerate(names):
        last = index == len(names) - 1
        if name == "**":
            expression += ".*" if last else "(?:[^/]+/)*"
            continue
        expression += "".join("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char)
                              for char in name)
        expression += "" if last else "/"
    return re.compile(expression + "(?:/.*)?", re.DOTALL)


class Refused(Exception):
    """A request is refused with an HTTP status and a one-line reason for the client."""

    def __init__(self, status: int, message: str, drain: bool = True, reason: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.drain = drain      # whether to read some of an unread upload before answering
        self.reason = reason    # a fixed word for the client's code to act on ("reason" in the answer)


@dataclass(frozen=True)
class Request:
    """What a client asked for, already checked against the configuration."""
    command: Sequence[str]
    image: str
    workdir: str
    cpus: float
    memory: str
    timeout: float
    network: str                    # a Docker network name taken from the configuration, or "none"
    caches: Sequence[ex.CacheVolume]
    outputs: Sequence[str]
    detach: bool
    warm: Optional[warmth.WarmRequest] = None       # the build directories to keep, when the repository asks
    env: Sequence[tuple[str, str]] = ()
    services: Sequence[ex.ServiceSpec] = ()
    gpus: bool = False              # the run is given the GPUs the configuration names


_REQUEST_KEYS = {"command", "image", "workdir", "cpus", "memory", "timeout", "network", "caches", "outputs", "detach",
                 "warm", "env", "services", "gpus"}
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SVC_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SVC_KEYS = {"image", "env", "ready", "ready_timeout", "memory", "cpus"}


def check_request(config: Config, raw: object, *, repo: str = "") -> Request:
    """Turn the decoded request object into a Request, or raise Refused.

    Anything not named here is refused, so there is no way to pass a docker
    flag. The image must be on the runner's allowlist; the network is the
    configured one or none; a cache is named by a short word and becomes the
    volume `vrun-cache-<scope>-<word>` (or `vrun-cache-<word>` when unscoped);
    sizes are held to the configured maxima. Warm paths are plain relative
    paths (warm.check); the volume they are kept in is named by the runner,
    from the ticket's client among other things.
    """
    def bad(message: str, status: int = 400) -> Refused:
        return Refused(status, message)

    def amount(name: str, default: float, limit: float) -> float:
        value = raw.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= limit:
            raise bad(f"{name} must be a number above 0 and at most {limit:g} on this runner")
        return value

    if not isinstance(raw, dict):
        raise bad("the run request must be a JSON object")
    unknown = sorted(str(key) for key in set(raw) - _REQUEST_KEYS)
    if unknown:
        raise bad(f"unknown request fields: {', '.join(unknown)[:200]}")
    command = raw.get("command")
    if (not isinstance(command, list) or not command or len(command) > _MAX_COMMAND_WORDS
            or any(not isinstance(word, str) or "\0" in word for word in command) or not command[0]):
        raise bad("command must be a non-empty list of strings")
    image = raw.get("image", config.default_image)
    if not isinstance(image, str) or not image:
        raise bad("the request names no image and this runner has no default")
    if image not in config.images:
        raise bad("that image is not on this runner's allowlist", 403)
    workdir = raw.get("workdir", "")
    if not isinstance(workdir, str):
        raise bad("workdir must be a string")
    memory = raw.get("memory", config.default_memory)
    if not isinstance(memory, str) or not _SIZE.fullmatch(memory) or _size(memory) > _size(config.max_memory):
        raise bad(f"memory must be a size such as 4g, at most {config.max_memory} on this runner")
    network = raw.get("network", "default")
    if network not in ("default", "none"):
        raise bad('network must be "default" or "none"')
    declared = raw.get("caches", {})
    if not isinstance(declared, dict) or len(declared) > config.max_caches:
        raise bad(f"caches must be an object of at most {config.max_caches} names and paths")
    caches = []
    scope_prefix = f"{tickets.cache_scope(repo)}-" if repo else ""
    for name, target in sorted(declared.items()):
        if not _CACHE_NAME.fullmatch(name) or not isinstance(target, str):
            raise bad("a cache needs a short lower-case name and a path")
        caches.append(ex.CacheVolume(ex.CACHE_PREFIX + scope_prefix + name, target))
    outputs = raw.get("outputs", [])
    if not isinstance(outputs, list) or len(outputs) > _MAX_OUTPUT_PATTERNS:
        raise bad(f"outputs must be a list of at most {_MAX_OUTPUT_PATTERNS} paths")
    try:
        for pattern in outputs:
            output_pattern(pattern)
    except ValueError as error:
        raise bad(str(error)) from None
    detach = raw.get("detach", False)
    if not isinstance(detach, bool):
        raise bad("detach must be true or false")
    gpus = raw.get("gpus", False)
    if not isinstance(gpus, bool):
        raise bad("gpus must be true or false")
    if gpus and not config.gpus:
        raise bad("this runner gives runs no GPU (its configuration names no gpus)", 403)
    kept = None
    if "warm" in raw:
        try:
            kept = warmth.check(raw["warm"])
        except ValueError as error:
            raise bad(str(error)) from None

    def check_env(obj, label):
        if not isinstance(obj, dict) or len(obj) > 32:
            raise bad(f"{label} must be an object of at most 32 environment variables")
        items = []
        for k, v in sorted(obj.items()):
            if not isinstance(k, str) or not _ENV_NAME.fullmatch(k):
                raise bad(f"{label}: invalid environment variable name {k!r}")
            if not isinstance(v, str) or "\0" in v or len(v) > 1024:
                raise bad(f"{label}.{k} must be a string of at most 1024 characters")
            items.append((k, v))
        return tuple(items)

    run_env = check_env(raw.get("env", {}), "env")
    raw_services = raw.get("services", {})
    if not isinstance(raw_services, dict) or len(raw_services) > 4:
        raise bad("services must be an object of at most 4 side services")
    allowed_svc_images = set(config.service_images) | set(config.images)
    services = []
    for svc_name, svc_raw in sorted(raw_services.items()):
        if not isinstance(svc_name, str) or not _SVC_NAME.fullmatch(svc_name):
            raise bad(f"invalid service name {svc_name!r}")
        if not isinstance(svc_raw, dict):
            raise bad(f"services.{svc_name} must be an object")
        extra_svc = sorted(str(k) for k in set(svc_raw) - _SVC_KEYS)
        if extra_svc:
            raise bad(f"services.{svc_name} has unknown fields: {', '.join(extra_svc)[:100]}")
        svc_image = svc_raw.get("image")
        if not isinstance(svc_image, str) or not svc_image:
            raise bad(f"services.{svc_name}.image must be a non-empty string")
        if svc_image not in allowed_svc_images:
            raise bad(f"service image {svc_image!r} is not on this runner's allowlist", 403)
        svc_env = check_env(svc_raw.get("env", {}), f"services.{svc_name}.env")
        svc_ready = svc_raw.get("ready", ())
        if svc_ready:
            if (not isinstance(svc_ready, list) or len(svc_ready) > 32
                    or any(not isinstance(w, str) or "\0" in w or not w for w in svc_ready)):
                raise bad(f"services.{svc_name}.ready must be a non-empty list of strings")
            svc_ready = tuple(svc_ready)
        else:
            svc_ready = ()
        rt = svc_raw.get("ready_timeout", 60.0)
        if isinstance(rt, bool) or not isinstance(rt, (int, float)) or not 0 < rt <= 180:
            raise bad(f"services.{svc_name}.ready_timeout must be between 1 and 180")
        svc_mem = svc_raw.get("memory", "1g")
        if not isinstance(svc_mem, str) or not _SIZE.fullmatch(svc_mem) or _size(svc_mem) > _size(config.max_memory):
            raise bad(f"services.{svc_name}.memory must be a size at most {config.max_memory}")
        svc_cpus = svc_raw.get("cpus", 1.0)
        if isinstance(svc_cpus, bool) or not isinstance(svc_cpus, (int, float)) or not 0 < svc_cpus <= config.cpu_limit:
            raise bad(f"services.{svc_name}.cpus must be above 0 and at most {config.cpu_limit:g}")
        services.append(ex.ServiceSpec(
            name=svc_name, image=svc_image, env=svc_env, ready=svc_ready,
            ready_timeout=float(rt), memory=svc_mem, cpus=float(svc_cpus),
        ))
    return Request(
        command=command, image=image, workdir=workdir,
        cpus=amount("cpus", min(config.default_cpus, config.cpu_limit), config.cpu_limit),
        memory=memory, timeout=amount("timeout", min(config.default_timeout, config.max_timeout), config.max_timeout),
        network=config.docker_network if network == "default" else "none",
        caches=caches, outputs=outputs, detach=detach, warm=kept,
        env=run_env, services=tuple(services), gpus=gpus)
