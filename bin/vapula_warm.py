"""The `[warm]` table of a repository's run file: the build directories kept between runs and how
much of them (docs/compute-offload.md, "Warm build directories"). Read by bin/vapula."""

import re

_SIZE = re.compile(r"([1-9][0-9]*)([bkmg]?)")
_UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}


def max_bytes(table):
    """The bytes `max_size` asks to keep, 0 when it is not there, or ValueError. A wish: the
    runner's own configuration says how much the repository may keep there."""
    if "max_size" not in table:
        return 0
    size = _SIZE.fullmatch(table["max_size"].lower()) if isinstance(table["max_size"], str) else None
    if not size:
        raise ValueError("max_size must be a size such as 8g")
    return int(size.group(1)) * _UNITS[size.group(2)]


_WARM_PATH = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
MAX_WARM_PATHS = 128


def warm_paths(values, _show):
    """The `[warm] paths` of the repository file as the runner takes them, or ValueError.

    Concrete paths are checked identically to `warm.check` in runner/vapula_runner/warm.py.
    A pattern whose last segment is literal (such as `tests/**/obj` or `src/*/bin`) is also
    accepted here and expanded against the snapshot's directories before sending. *_show*
    makes a value fit to print.
    """
    found = []
    for value in values:
        path = value[:-1] if value.endswith("/") and len(value) > 1 else value
        names = path.split("/")
        if any(name in (".", "..") for name in names):
            raise ValueError(f"{_show(value)!r} must be relative and stay inside the tree")
        if any(name.lower() == ".git" for name in names):
            raise ValueError(f"{_show(value)!r} is inside .git")
        if len(names) > 16:
            raise ValueError(f"{_show(value)!r} is too deep")
        if any(char in names[-1] for char in "*?["):
            raise ValueError(f"{_show(value)!r} has wildcards in its last segment; the directory "
                             "name must be literal, such as tests/**/obj")
        if any(char in path for char in "*?["):
            if not all(name and re.fullmatch(r"[A-Za-z0-9._*?\[\]-]+", name) for name in names[:-1]) \
                    or not _WARM_PATH.fullmatch(names[-1]) or len(path) > 255:
                raise ValueError(f"{_show(value)!r} must be a relative path/pattern of plain names "
                                 "with a literal directory name, at most 255 characters")
        else:
            if not _WARM_PATH.fullmatch(path) or len(path) > 255:
                raise ValueError(f"{_show(value)!r} must be a relative path of plain names "
                                 "(letters, digits, '.', '_' and '-'), at most 255 characters")
        found.append(path)
    if len(found) > MAX_WARM_PATHS:
        raise ValueError(f"at most {MAX_WARM_PATHS} paths")
    for path in found:
        if found.count(path) > 1:
            raise ValueError(f"{path!r} is listed twice")
        if not any(char in path for char in "*?[") and any(
                not any(char in other for char in "*?[") and path.startswith(other + "/") for other in found):
            raise ValueError(f"{path!r} lies inside another warm path")
    return found
