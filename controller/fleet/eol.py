"""Published end-of-life dates from endoflife.date.

A product (go, python, docker-engine, ...) has release cycles. A cycle is
supported while its `eol` is false or a date still in the future; `eol: true`
or a date on or before today retires it. Responses are cached for the life of
the process: one upkeep pass asks once per product.
"""

from __future__ import annotations

from datetime import date
import re
from typing import Callable, Optional

from . import maintenance

API = "https://endoflife.date/api"
SOURCE = "endoflife.date"
_PRODUCT = re.compile(r"[a-z0-9][a-z0-9.-]*")


def cycle_order(cycle):
    """Sort key for a cycle name: numeric parts compared as numbers."""
    return tuple(int(part) if part.isdigit() else -1 for part in re.split(r"[.-]", cycle))


def _day(value):
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def retired(row, today):
    """True when the cycle's end-of-life is `true` or a date on or before `today`."""
    value = row.get("eol")
    if isinstance(value, bool):
        return value
    day = _day(value)
    if day is None:
        raise ValueError(f"cycle {row.get('cycle')!r} has no readable end-of-life: {value!r}")
    return today >= day


def _released(row, today):
    day = _day(row.get("releaseDate"))
    return day is None or day <= today


class EolClient:
    """endoflife.date product cycles, fetched through `fetch(url)` and cached."""

    def __init__(self, fetch: Optional[Callable] = None):
        self._fetch = fetch or maintenance.public_json
        self._cache: dict[str, list[dict]] = {}
        self._errors: dict[str, Exception] = {}

    def cycles(self, product):
        """Every cycle row of `product`, oldest first. Raises when the feed does not answer.

        A failed product is not asked again by this client: one pass reports it once.
        """
        if not isinstance(product, str) or not _PRODUCT.fullmatch(product):
            raise ValueError(f"invalid endoflife.date product: {product!r}")
        if product in self._errors:
            raise self._errors[product]
        if product not in self._cache:
            try:
                rows = self._fetch(f"{API}/{product}.json")
                if not isinstance(rows, list) or not rows or not all(
                        isinstance(row, dict) and isinstance(row.get("cycle"), (str, int))
                        and not isinstance(row.get("cycle"), bool) for row in rows):
                    raise ValueError(f"unexpected endoflife.date response for {product}")
            except Exception as exc:
                self._errors[product] = exc
                raise
            rows = [{**row, "cycle": str(row["cycle"])} for row in rows]
            self._cache[product] = sorted(rows, key=lambda row: cycle_order(row["cycle"]))
        return self._cache[product]

    def cycle(self, product, version):
        """The cycle row a version belongs to (longest cycle prefix on '.' boundaries), or None."""
        best = None
        for row in self.cycles(product):
            name = row["cycle"]
            if version == name or version.startswith(name + "."):
                if best is None or len(name) > len(best["cycle"]):
                    best = row
        return best

    def supported_cycles(self, product, today, released_only=True):
        """Cycle rows still supported on `today`, oldest first.

        A cycle whose release date is after `today` is a pre-release and is left
        out unless `released_only` is False.
        """
        return [row for row in self.cycles(product) if not retired(row, today)
                and (not released_only or _released(row, today))]

    def newest_stable(self, product, today=None):
        """The newest released, supported cycle row (`latest` is its newest release), or None."""
        supported = self.supported_cycles(product, today or date.today())
        return supported[-1] if supported else None


_CLIENTS: dict[Callable, EolClient] = {}


def client(fetch: Optional[Callable] = None):
    """The process-wide client for `fetch` (public_json by default)."""
    fetch = fetch or maintenance.public_json
    if fetch not in _CLIENTS:
        _CLIENTS[fetch] = EolClient(fetch)
    return _CLIENTS[fetch]
