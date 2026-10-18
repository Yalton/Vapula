"""Host components and their published end of life.

Host components are what a repository runs on rather than imports: Dockerfile
base images, the Go toolchain its go.mod names, the Python its pyproject.toml
requires. They are not language-specific, so this check runs for every
enrolled repository. Each maps to an endoflife.date product; a cycle past its
end of life is an end_of_support finding. Whatever cannot be read exactly is a
gap, never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import re
import tomllib
from typing import Callable, Optional

from . import eol, isolation
from .maintenance_ecosystems import ReadFile

# list_files(directory) returns repository-relative file paths directly in
# `directory` ("" is the root) at the pinned commit, or None when it is absent.
ListFiles = Callable[[str], Optional[list]]

DOCKERFILE_DIRECTORIES = ("", "docker", "dockerfiles")

# Official images whose tag leads with the version of an endoflife.date product.
LANGUAGE_IMAGES = {"golang": "go", "python": "python", "node": "nodejs",
                   "docker": "docker-engine"}
DISTRO_IMAGES = {"alpine": "alpine-linux", "debian": "debian", "ubuntu": "ubuntu"}
# Every endoflife.date product this module maps a component to. A host
# manifest in .fleet.json (fleet/project.py) may name only these.
HOST_PRODUCTS = frozenset(LANGUAGE_IMAGES.values()) | frozenset(DISTRO_IMAGES.values())
CODENAMES = {
    "trixie": ("debian", "13"), "bookworm": ("debian", "12"), "bullseye": ("debian", "11"),
    "buster": ("debian", "10"), "stretch": ("debian", "9"),
    "noble": ("ubuntu", "24.04"), "jammy": ("ubuntu", "22.04"), "focal": ("ubuntu", "20.04"),
    "bionic": ("ubuntu", "18.04"),
}
# The docker image's own variants say nothing about a distribution.
NO_DISTRO = {"docker"}
_VERSION = re.compile(r"\d+(\.\d+)*")


@dataclass(frozen=True)
class HostComponent:
    component: str    # issue component, e.g. docker-image:alpine, go, python
    product: str      # endoflife.date product
    version: str      # as written, e.g. 3.19.0
    source: str       # repository-relative file
    declaration: str  # the line it came from


@dataclass
class HostInventory:
    components: list[HostComponent] = field(default_factory=list)
    # What the repository declares but cannot be read exactly. It cannot change
    # at the same commit, so these are notes: they never block the period.
    gaps: list[str] = field(default_factory=list)


def _instructions(text):
    """Dockerfile instructions with continuations joined and comments dropped."""
    lines, current = [], ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1].strip() + " "
            continue
        lines.append((current + stripped).strip())
        current = ""
    if current.strip():
        lines.append(current.strip())
    return lines


def _distro(token, image, source, declaration):
    """Components and gaps for one variant token of a language image tag."""
    alpine = re.fullmatch(r"alpine(\d+\.\d+(\.\d+)*)?", token)
    if alpine:
        if alpine.group(1):
            return [HostComponent("docker-image:alpine", "alpine-linux", alpine.group(1),
                                  source, declaration)], []
        return [], [f"{source}: {image} names alpine without a release"]
    if token in CODENAMES:
        name, version = CODENAMES[token]
        return [HostComponent(f"docker-image:{name}", DISTRO_IMAGES[name], version,
                              source, declaration)], []
    return [], []


def image_components(image, source, declaration=""):
    """Host components for one FROM image reference, and gaps for what cannot be read."""
    declaration = declaration or f"FROM {image}"
    if "$" in image:
        return [], [f"{source}: base image {image} is set by a build argument"]
    if image == "scratch":
        return [], []  # an empty image: nothing in it can reach end of life
    reference, _, digest = image.partition("@")
    name, tag = reference, ""
    if ":" in reference.rsplit("/", 1)[-1]:
        name, tag = reference.rsplit(":", 1)
    if digest and not tag:
        return [], [f"{source}: base image {image} is pinned by digest only"]
    short = name
    for prefix in ("docker.io/library/", "docker.io/", "library/"):
        if short.startswith(prefix):
            short = short[len(prefix):]
            break
    if short not in LANGUAGE_IMAGES and short not in DISTRO_IMAGES:
        return [], [f"{source}: base image {name} has no known end-of-life product"]
    if tag in ("", "latest"):
        return [], []  # floating to the newest release, which is supported
    tokens = tag.split("-")
    found, gaps = [], []
    if short in DISTRO_IMAGES:
        version = tokens[0]
        if tokens[0] in CODENAMES and CODENAMES[tokens[0]][0] == short:
            version = CODENAMES[tokens[0]][1]
        elif not _VERSION.fullmatch(version):
            return [], [f"{source}: cannot read a release from {short}:{tag}"]
        return [HostComponent(f"docker-image:{short}", DISTRO_IMAGES[short], version,
                              source, declaration)], []
    if not _VERSION.fullmatch(tokens[0]):
        return [], [f"{source}: cannot read a version from {short}:{tag}"]
    found.append(HostComponent(f"docker-image:{short}", LANGUAGE_IMAGES[short], tokens[0],
                               source, declaration))
    if short in NO_DISTRO:
        return found, gaps
    variants = tokens[1:]
    for token in variants:
        rows, missing = _distro(token, f"{short}:{tag}", source, declaration)
        found.extend(rows)
        gaps.extend(missing)
    if "slim" in variants and not any(token in CODENAMES for token in variants):
        gaps.append(f"{source}: {short}:{tag} names a debian slim image without a release")
    return found, gaps


def dockerfile_components(path, text):
    """Host components from a Dockerfile's FROM lines; build stages are not images."""
    found, gaps, stages = [], [], set()
    for line in _instructions(text):
        words = line.split()
        if len(words) < 2 or words[0].upper() != "FROM":
            continue
        words = [word for word in words[1:] if not word.startswith("--")]
        if not words:
            continue
        image = words[0]
        if image.lower() not in stages:
            rows, missing = image_components(image, path, line)
            found.extend(rows)
            gaps.extend(missing)
        if len(words) >= 3 and words[1].upper() == "AS":
            stages.add(words[2].lower())
    return found, gaps


def go_components(read_file):
    """The Go cycle go.mod claims: its `go` line, else its `toolchain`."""
    text = read_file("go.mod")
    if text is None:
        return [], []
    directive = re.search(r"(?m)^go\s+(\d+\.\d+(?:\.\d+)?)\s*(?://.*)?$", text)
    toolchain = re.search(r"(?m)^toolchain\s+go(\d+\.\d+(?:\.\d+)?)\S*\s*(?://.*)?$", text)
    match = directive or toolchain
    if not match:
        return [], ["go.mod names no go version"]
    return [HostComponent("go", "go", match.group(1), "go.mod", match.group(0).strip())], []


def python_components(read_file):
    """The oldest Python a pyproject.toml `requires-python` admits."""
    text = read_file("pyproject.toml")
    if text is None:
        return [], []
    try:
        spec = (tomllib.loads(text).get("project") or {}).get("requires-python")
    except tomllib.TOMLDecodeError as exc:
        return [], [f"pyproject.toml is not valid TOML: {exc}"]
    if spec is None:
        return [], []
    if not isinstance(spec, str):
        return [], ["pyproject.toml requires-python is not a string"]
    for clause in spec.split(","):
        match = re.fullmatch(r"\s*(>=|~=|==|>)\s*(\d+(?:\.\d+)*)(\.\*)?\s*", clause)
        if match:
            return [HostComponent("python", "python", match.group(2), "pyproject.toml",
                                  f"requires-python = {spec!r}")], []
    return [], [f"pyproject.toml requires-python {spec!r} has no lower bound"]


def _dockerfile_paths(list_files):
    if list_files is None:
        return [f"{directory}/Dockerfile" if directory else "Dockerfile"
                for directory in DOCKERFILE_DIRECTORIES]
    paths = []
    for directory in DOCKERFILE_DIRECTORIES:
        listed = list_files(directory)
        if listed is None:
            if not directory:
                raise ValueError("repository root could not be listed")
            continue
        paths.extend(sorted(path for path in listed
                            if path.rsplit("/", 1)[-1].lower().startswith("dockerfile")))
    return paths


def runs_under_docker(read_file: ReadFile, list_files: Optional[ListFiles] = None) -> bool:
    """Whether the repository builds under Docker: a Dockerfile where host_components reads them.

    The live check builds the program from its Dockerfile and runs it on a
    docker-engine, so only such a repository can be given a scenario.
    """
    return any(read_file(path) is not None for path in _dockerfile_paths(list_files))


def host_components(read_file: ReadFile, list_files: Optional[ListFiles] = None):
    """Every host component the repository declares at its pinned commit.

    Without `list_files` only the conventional Dockerfile names are read.
    """
    inventory = HostInventory()
    for path in _dockerfile_paths(list_files):
        text = read_file(path)
        if text is None:
            continue
        rows, gaps = dockerfile_components(path, text)
        inventory.components.extend(rows)
        inventory.gaps.extend(gaps)
    for reader in (go_components, python_components):
        rows, gaps = reader(read_file)
        inventory.components.extend(rows)
        inventory.gaps.extend(gaps)
    return inventory


def end_of_support(components, client, today: date):
    """UpkeepFindings for retired cycles in use, plus gaps and notes.

    One finding per component and cycle; every place that uses it is evidence.
    `gaps` are feed failures (retry next scan); `notes` are declared versions
    endoflife.date has no cycle for, which cannot change at the same commit.
    """
    from .maintenance_upkeep import END_OF_SUPPORT, UpkeepFinding
    groups, gaps, notes = {}, [], []
    for row in components:
        try:
            cycle = client.cycle(row.product, row.version)
        except Exception as exc:  # noqa: BLE001 - one product must not hide the others
            gaps.append(f"endoflife.date {row.product} did not answer for {row.source}: {exc}")
            continue
        if cycle is None:
            notes.append(f"no endoflife.date cycle for {row.product} {row.version} "
                        f"({row.source})")
            continue
        groups.setdefault((row.component, row.product, cycle["cycle"]), (cycle, []))[1].append(row)
    found = []
    for (component, product, name), (cycle, rows) in groups.items():
        try:
            if not eol.retired(cycle, today):
                continue
            supported = client.supported_cycles(product, today)
        except ValueError as exc:
            gaps.append(f"endoflife.date {product} {name}: {exc}")
            continue
        later = [row["cycle"] for row in supported
                 if eol.cycle_order(row["cycle"]) > eol.cycle_order(name)]
        evidence = {
            "product": product, "cycle": name, "eol": cycle.get("eol"),
            "in_use": [{"source": row.source, "version": row.version,
                        "declaration": row.declaration} for row in rows],
            "oldest_supported_after": later[0] if later else None,
            "newest_supported": supported[-1]["cycle"] if supported else None,
        }
        found.append(UpkeepFinding(END_OF_SUPPORT, product, component, name, evidence,
                                   eol.SOURCE))
    return found, gaps, notes


# One FROM instruction: its flags, the image reference, then the rest (AS name).
_FROM = re.compile(rb"(\s*FROM\s+(?:--\S+\s+)*)(\S+)(.*)", re.IGNORECASE | re.DOTALL)
_FROM_MARK = b"\0FROM\0"


def _from_instructions(data):
    """(`data` with each FROM instruction replaced by a mark, the FROM instructions).

    A FROM instruction runs on through its continuation lines. A line that
    continues another instruction is never one, and comment and blank lines
    do not end a continuation, as Docker reads them.
    """
    rest, found, current, continued = [], [], None, False
    for line in data.splitlines(keepends=True):
        stripped = line.strip()
        comment = not stripped or stripped.startswith(b"#")
        if (not comment and current is None and not continued
                and re.match(rb"\s*FROM\s", line, re.IGNORECASE)):
            current = b""
        if current is None:
            rest.append(line)
        else:
            current += line
        if comment:
            continue
        continued = stripped.endswith(b"\\")
        if current is not None and not continued:
            found.append(current)
            rest.append(_FROM_MARK)
            current = None
    if current is not None:
        found.append(current)
        rest.append(_FROM_MARK)
    return b"".join(rest), found


def _image_name(reference):
    """An image reference without its tag and digest."""
    name = reference.partition(b"@")[0]
    if b":" in name.rsplit(b"/", 1)[-1]:
        name = name.rsplit(b":", 1)[0]
    return name


def base_image_moves(path, before, after):
    """(refusal, moves): whether a Dockerfile changed only its FROM lines' image tags or digests.

    `before` and `after` are the file's bytes. Everything but the FROM lines
    must be identical, byte for byte and in place; each FROM line may change
    only the tag or digest of its image, never the image name, its flags
    (--platform) or its stage name. `moves` lists "old -> new" per changed line.
    """
    if re.search(rb"(?im)^\s*#\s*escape\s*=", before + b"\n" + after):
        return f"{path} sets its own escape character, so its FROM lines cannot be read", []
    rest_before, old = _from_instructions(before)
    rest_after, new = _from_instructions(after)
    if rest_before != rest_after or len(old) != len(new):
        return f"{path} changes more than the base image in its FROM lines", []
    moves = []
    for was, now in zip(old, new):
        if was == now:
            continue
        a, b = _FROM.fullmatch(was), _FROM.fullmatch(now)
        if (not a or not b or (a.group(1), a.group(3)) != (b.group(1), b.group(3))
                or _image_name(a.group(2)) != _image_name(b.group(2))):
            return (f"{path} changes a FROM line beyond its image tag or digest (the image "
                    "name, --platform and the stage name must stay)"), []
        moves.append(f"{a.group(2).decode(errors='replace')} -> "
                     f"{b.group(2).decode(errors='replace')}")
    return "", moves


def is_host_component(component):
    """Whether an end_of_support target names a host component rather than a dependency."""
    return component in ("go", "python") or component.startswith("docker-image:")


def verify_moved(read_file, list_files, component, retired, client, today: date):
    """(passed, detail): the candidate's `component` left cycle `retired` for a supported one.

    Every place that still declares it must name a released cycle that
    endoflife.date supports today. A version with no cycle refuses; a feed
    that does not answer raises isolation.InfrastructureError (retry later).
    Neither ever counts as supported.
    """
    inventory = host_components(read_file, list_files)
    rows = [row for row in inventory.components if row.component == component]
    if not rows:
        if inventory.gaps:
            return False, (f"{component} could not be read in the candidate: "
                           f"{inventory.gaps[0]}")
        return True, f"{component} is no longer declared"
    for row in rows:
        try:
            cycle = client.cycle(row.product, row.version)
            if cycle is None:
                return False, (f"endoflife.date has no {row.product} cycle for {row.version} "
                               f"({row.source}), so it is not shown supported")
            if cycle["cycle"] == retired:
                return False, f"{row.source} still uses retired {row.product} {retired}"
            if eol.retired(cycle, today):
                return False, (f"{row.source} moved to {row.product} {cycle['cycle']}, which "
                               "is itself past its end of life")
            supported = {item["cycle"] for item in client.supported_cycles(row.product, today)}
        except Exception as exc:  # noqa: BLE001 - a feed that fails never proves support
            # Unknown, not wrong: InfrastructureError defers the candidate.
            raise isolation.InfrastructureError(
                f"endoflife.date {row.product} did not answer, so {component} is not shown "
                f"supported: {exc}") from exc
        if cycle["cycle"] not in supported:
            return False, (f"{row.source} moved to {row.product} {cycle['cycle']}, which is "
                           "not released yet")
    cycles = ", ".join(sorted({row.version for row in rows}))
    return True, f"{component} moved off retired {retired} to supported {cycles}"


def host_end_of_support(context):
    """Upkeep producer: retired host components, plus a gap for each one not readable."""
    from .maintenance_upkeep import UpkeepGap
    inventory = host_components(context.read_file, context.list_files)
    today = context.now.date() if context.now else date.today()
    findings, gaps, notes = end_of_support(inventory.components, eol.client(context.fetch),
                                           today)
    return [*findings, *(UpkeepGap(gap) for gap in gaps),
            *(UpkeepGap(note, blocks_period=False) for note in inventory.gaps + notes)]
