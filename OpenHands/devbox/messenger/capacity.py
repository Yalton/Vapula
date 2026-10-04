"""Whether a contact may start a direct task now, and on which provider.

A pinned contact waits for its own provider; it never switches. The umbrella
Frontier contact takes whichever provider has room. Usage polling is slow
(it calls the vendors), so it is cached.
"""

from __future__ import annotations

import time

from fleet import broker_client, usage


class Capacity:
    def __init__(self, status=broker_client.status, ttl=60.0, clock=time.monotonic):
        self._status, self._ttl, self._clock = status, ttl, clock
        self._cached, self._at, self._error = None, None, ""

    def _usage(self):
        if self._at is not None and self._clock() - self._at < self._ttl:
            return self._cached, self._error
        try:
            providers = self._status()
            self._cached = {name: (providers.get(name) or {}).get("window")
                            if (providers.get(name) or {}).get("state") == "ok" else None
                            for name in usage.PROVIDERS}
            self._error = ""
        except (broker_client.BrokerUnavailable, RuntimeError) as exc:
            self._cached, self._error = {name: None for name in usage.PROVIDERS}, f"broker unavailable ({exc})"
        self._at = self._clock()
        return self._cached, self._error

    def decide(self, contact):
        if contact.tier == "local":
            return "local", ""
        used, error = self._usage()
        if error:
            return None, error
        if contact.provider:
            window = used.get(contact.provider)
            if usage.available(contact.provider, window):
                return contact.provider, ""
            if not window:
                return None, f"{contact.provider} usage unknown (needs login?)"
            return None, (f"{contact.provider} at 5h {window['five_hour']:.0f}% / "
                          f"7d {window['seven_day']:.0f}% (gate {usage.THRESHOLD:.0f}%)")
        chosen = usage.choose_provider(used)
        return (chosen, "") if chosen else (None, "no frontier provider under the usage gate")
