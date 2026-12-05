"""How many jobs each settings agent runs, whoever started them (vap-4vqk.3).

An agent's max_concurrent ("Concurrent job limit" in the settings) counts its
direct jobs, team work, publication reviews and repairs, and the ticket
workers the scanner starts. Vapula's store knows the first group; the view
registry knows the scanner's workers. The scanner asks here before each
launch, so a launch never takes an agent past its limit.

An agent at its limit is a wait, never a failed launch: AgentAtLimit is a
launch.ProviderBusy, which every launch path already treats that way.

Counting fails open. A Docker that cannot list containers falls back to the
registry's own record of live workers; a store that cannot be read counts as
no controller jobs. Either problem is reported, and neither holds the fleet.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

from fleet import isolation, launch, settings as fleet_settings, view_registry
from vapula import direct_containers


class AgentAtLimit(launch.ProviderBusy):
    """The agent already runs as many jobs as its concurrent job limit allows."""


def limit_reason(agent) -> str:
    # Stable per agent, so a wait reported once per reason is not reported every scan.
    return f"agent {agent.id} is at its concurrent job limit ({agent.max_concurrent})"


# Containers that are agents and take a host slot; helpers such as fleet-search-mcp do not.
AGENT_CONTAINER_PREFIXES = ("fleet-worker-", "fleet-direct-", "fleet-eval-")


def _docker_names():
    return isolation._run(["ps", "--format", "{{.Names}}"], timeout=30).stdout.split()


def _running_containers():
    """Names of the running containers, or None when Docker cannot be asked."""
    try:
        return set(_docker_names())
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  agent slots: could not ask Docker which workers run ({exc}); "
              "counting the registry's live workers", file=sys.stderr)
        return None


def launch_budget(settings, override=None):
    """How many agents this scan may start (vap-emhw.1): fleet.max_running_agents less the agent
    containers already running, so one scan fills every free slot. *override* is --max-spawn.

    When Docker cannot be asked, the scan starts at most one, as the shipped timer used to.
    Each agent's own limit is checked per launch (check, DispatchHold).
    """
    if override is not None:
        return max(0, override)
    limit = (settings.fleet.running_agent_limit() if settings is not None
             else fleet_settings.DEFAULT_MAX_RUNNING_AGENTS)
    try:
        listed = _docker_names()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  launch slots: could not ask Docker which agents run ({exc}); "
              "starting at most one", file=sys.stderr)
        return min(1, limit)
    running = sum(1 for name in listed if name.startswith(AGENT_CONTAINER_PREFIXES))
    budget = max(0, limit - running)
    print(f"  launch slots: {running} of {limit} agents running, {budget} free")
    return budget


def ticket_workers(running=None) -> Counter:
    """Live scanner workers per agent id: registry entries not yet stopped, and,
    when *running* (container names) is given, still running in Docker."""
    counts: Counter = Counter()
    for name, entry in view_registry.load().items():
        if not isinstance(entry, dict) or entry.get("stopped_at") or not entry.get("agent_id"):
            continue
        if running is not None and name not in running:
            continue
        counts[entry["agent_id"]] += 1
    return counts


# Store.running_by_agent's query (controller/vapula/store.py), run here on a read-only
# connection: the slots each agent fills with live direct threads, and team or publication
# workers. test_agent_slots runs both on one store, so the copies cannot drift apart.
RUNNING_BY_AGENT_SQL = """
SELECT agent, COUNT(*) AS n FROM (
    SELECT COALESCE(NULLIF(a.agent, ''), t.contact) AS agent
    FROM threads t LEFT JOIN attempts a ON a.id = (
        SELECT id FROM attempts
        WHERE thread_id = t.id AND role = '' AND finished_at IS NULL
        ORDER BY id DESC LIMIT 1
    )
    WHERE t.kind = 'direct' AND t.state IN ('starting', 'planning', 'running')
    UNION ALL
    SELECT COALESCE(NULLIF(a.agent, ''), t.contact) AS agent
    FROM attempts a JOIN threads t ON t.id = a.thread_id
    WHERE a.finished_at IS NULL AND (
        t.kind = 'team' OR (t.kind = 'direct'
        AND a.role IN ('publication-review', 'publication-repair'))
    )
) GROUP BY agent
"""


def _read_store(path: Path) -> dict:
    """{agent id: jobs} from Vapula's store, opened read-only and never migrated; {} with none."""
    if not path.exists():
        return {}
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        return dict(db.execute(RUNNING_BY_AGENT_SQL).fetchall())


def controller_jobs(db=None) -> Counter:
    """Vapula's own jobs per agent id, read from its store without changing it."""
    path = Path(db) if db else direct_containers.default_db()
    try:
        return Counter(_read_store(path))
    except (sqlite3.Error, OSError) as exc:
        print(f"  agent slots: Vapula's store {path} is unreadable ({exc}); "
              "counting no controller jobs", file=sys.stderr)
        return Counter()


def running(db=None) -> Counter:
    """Jobs per agent id across the scanner and Vapula."""
    return ticket_workers(_running_containers()) + controller_jobs(db)


def at_limit(agent, counts: Counter) -> bool:
    return agent is not None and counts.get(agent.id, 0) >= agent.max_concurrent


def check(agent, counts: Counter | None = None) -> None:
    """Raise AgentAtLimit when *agent* has no free slot; None (no agent) passes."""
    if agent is None:
        return
    if at_limit(agent, running() if counts is None else counts):
        raise AgentAtLimit(limit_reason(agent))


class DispatchHold:
    """One dispatch's view of agent slots: which agents' beads it may still claim.

    An agent at its limit has its beads left unclaimed: its agent:<id> pin is
    excluded from every claim pass, and each tier it takes tickets for from
    the passes that claim unpinned beads. The pinned pass keeps those tiers,
    so a bead pinned to another agent on the same tier is still claimed.
    """

    def __init__(self, settings, tiers, *, plain: list, pinned: list, hand_back,
                 counts: Counter | None = None):
        # No settings (isolated unit callers): no agents to count or hold.
        if counts is None:
            counts = running() if settings is not None else Counter()
        self.settings, self.tiers, self.counts = settings, tiers, counts
        self.plain, self.pinned = plain, pinned  # exclude-label lists, extended in place
        self.hand_back = hand_back  # (bead, why): reopen a claimed bead as a wait

    def full(self, agent) -> bool:
        return at_limit(agent, self.counts)

    def hold(self, agent) -> None:
        pin = f"agent:{agent.id}"
        tiers = [f"tier:{tier}" for tier in self.tiers
                 if (taker := self.settings.ticket_agent(tier)) is not None and taker.id == agent.id]
        for labels in self.plain:
            labels.extend([label for label in (pin, *tiers) if label not in labels])
        for labels in self.pinned:
            if pin not in labels:
                labels.append(pin)
        print(f"  {limit_reason(agent)}; its beads wait for a free slot")

    def hold_full(self) -> None:
        for agent in self.settings.active() if self.settings is not None else ():
            if self.full(agent):
                self.hold(agent)

    def took(self, agent) -> None:
        """Count a worker just started for *agent*; hold it once that fills its last slot."""
        if agent is None:
            return
        self.counts[agent.id] += 1
        if self.full(agent):
            self.hold(agent)

    def wait(self, bead, agent, why, passes, after):
        """Hand back *bead*, whose agent is full, and keep claiming for other agents.

        Holding the agent can exclude its tier from the plain pass, so a pinned
        pass (agent:*) is added at *after* if *passes* has none: pins to other
        agents on that tier still run this scan.
        """
        self.hand_back(bead, why)
        self.hold(agent)
        pinned = self.pinned[0]
        if not any(labels is pinned for labels, _ in passes):
            passes.insert(after, (pinned, "agent:*"))
