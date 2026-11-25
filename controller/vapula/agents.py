"""Vapula's live view of the fleet settings: agents as contacts, limits and engines.

LiveConfig wraps Vapula's config.json. Agents, their limits and engines, and
the usage threshold are read from fleet settings, so a saved change applies
to the next task without a restart.
"""

from __future__ import annotations

from dataclasses import replace

from fleet import settings as fleet_settings
from fleet import view_registry
from vapula.config import PAST_GATE, Contact  # noqa: F401 - PAST_GATE is part of this module's API


def contact(agent, label=None) -> Contact:
    """The Contact the engine, capacity and ticket code already understand, for one agent."""
    provider = agent.engine.provider
    if provider in fleet_settings.LOCAL_PROVIDERS:
        # "local": no usage gate, and its own ticket threads.
        tier, pinned = provider, None
    elif provider == "frontier":
        tier, pinned = "frontier", None
    else:
        tier, pinned = "frontier", provider
    return Contact(agent.id, agent.name, tier, pinned, agent.modes, agent.handle, agent.avatar,
                   agent.engine.summary(label), agent.archived, bool(agent.engine.fallback_model),
                   agent.engine.fallback_model, agent.engine.model_for(), agent.past_usage_gate,
                   max_concurrent=agent.max_concurrent)


def worker_limit(contact):
    return (contact.max_concurrent if contact.max_concurrent is not None
            else fleet_settings.default_max_concurrent(contact.tier))


def worker_wait(contact, running):
    limit = worker_limit(contact)
    if running < limit:
        return ""
    jobs = "job" if running == 1 else "jobs"
    return f"waiting: {contact.id} has {running} {jobs} running (limit {limit})"


def job_contact(contact, override):
    """*contact* as one job sees it: the job's on/off override wins over the agent's setting."""
    if contact is None or override not in ("on", "off"):
        return contact
    return replace(contact, past_gate=override == "on")


class LiveConfig:
    def __init__(self, cfg, path=None, *, alert=view_registry.record_alert, model_label=None):
        self._cfg, self._path, self._alert = cfg, path, alert
        self.model_label = model_label  # (provider, model) -> display name or None; cache-only
        self._alerted = ""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._cfg, name)

    def settings(self):
        """The current settings; a newly broken file raises one controller alert."""
        settings = fleet_settings.current(self._path)
        error = fleet_settings.last_error(self._path)
        if error and error != self._alerted:
            self._alert(f"fleet settings: {error}; keeping the last good settings")
        self._alerted = error
        return settings

    @property
    def contacts(self):
        return tuple(contact(agent, self.model_label) for agent in self.settings().active())

    @property
    def all_contacts(self):
        """Every agent, archived ones included: what the UI lists. Dispatch uses `contacts`."""
        return tuple(contact(agent, self.model_label) for agent in self.settings().agents)

    def contact(self, contact_id):
        """Any agent, archived ones included, so their threads still open."""
        agent = self.settings().agent(contact_id)
        return contact(agent, self.model_label) if agent is not None else None

    def usage_threshold(self):
        return float(self.settings().fleet.usage_threshold)

    def engine_for(self, contact_id, provider):
        settings = self.settings()
        agent = settings.agent(contact_id)
        return settings.engine_for(agent, provider) if agent is not None else None

    def planner_engine(self, provider, contact_id=None):
        """The engine a beaded thread's planner runs on *provider*.

        The thread's own agent when it can run that provider; else the active
        auto agent (claude or codex); else the first active agent pinned to
        the provider; else None.
        """
        settings = self.settings()
        own = settings.agent(contact_id) if contact_id else None

        def runs(agent):
            if agent.engine.runtime == "auto":
                return provider in fleet_settings.AUTO_PROVIDERS or (provider == "local" and bool(agent.engine.fallback_model))
            return agent.engine.provider == provider

        candidates = [own] if own is not None and not own.archived else []
        candidates += [a for a in settings.active() if a.engine.runtime == "auto"]
        candidates += [a for a in settings.active() if a.engine.provider == provider]
        for agent in candidates:
            if runs(agent):
                return settings.engine_for(agent, provider)
        return None
