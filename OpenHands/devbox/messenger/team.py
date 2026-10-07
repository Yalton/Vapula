"""Team rules for team jobs: shape, live checks, builder order, reviewer substitution.

The default team lives in fleet settings (fleet/settings.py); a job keeps its
own copy, so these functions take the job's team as a plain dict.
"""

from __future__ import annotations

from fleet import settings as fleet_settings


class TeamError(ValueError):
    def __init__(self, message, field="team"):
        super().__init__(message)
        self.message, self.field = message, field


def parse(raw):
    """The job's team as a clean dict, or TeamError naming the bad field."""
    if not isinstance(raw, dict) or set(raw) != fleet_settings.TEAM_KEYS:
        raise TeamError(f"team needs exactly: {', '.join(sorted(fleet_settings.TEAM_KEYS))}")

    def agent_id(value, field):
        if not isinstance(value, str) or not fleet_settings.ID.fullmatch(value):
            raise TeamError("must name an agent", field)
        return value

    builders = raw["builders"]
    if (not isinstance(builders, list) or not 1 <= len(builders) <= fleet_settings.TEAM_BUILDERS
            or len(set(map(str, builders))) != len(builders)):
        raise TeamError(f"builders must be 1-{fleet_settings.TEAM_BUILDERS} different agents", "team.builders")
    cap = raw["max_parallel"]
    if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= fleet_settings.TEAM_PARALLEL:
        raise TeamError(f"must be 1-{fleet_settings.TEAM_PARALLEL}", "team.max_parallel")
    return {"lead": agent_id(raw["lead"], "team.lead"),
            "builders": [agent_id(b, f"team.builders.{i}") for i, b in enumerate(builders)],
            "piece_reviewer": agent_id(raw["piece_reviewer"], "team.piece_reviewer"),
            "final_reviewer": agent_id(raw["final_reviewer"], "team.final_reviewer"),
            "max_parallel": cap}


def _slots(team):
    yield "team.lead", team["lead"]
    for i, builder in enumerate(team["builders"]):
        yield f"team.builders.{i}", builder
    yield "team.piece_reviewer", team["piece_reviewer"]
    yield "team.final_reviewer", team["final_reviewer"]


def check(team, settings):
    """[(field, message)] for every slot whose agent cannot work right now."""
    problems = []
    for field, agent_id in _slots(team):
        agent = settings.agent(agent_id)
        if agent is None:
            problems.append((field, f"no agent {agent_id}"))
        elif agent.archived:
            problems.append((field, f"{agent.name} is archived"))
        elif "direct" not in agent.modes:
            problems.append((field, f"{agent.name} does not take direct tasks"))
    return problems


def effective_parallel(team, max_direct_workers):
    return max(1, min(team["max_parallel"], max_direct_workers))


def builder_order(team, settings):
    """The team's usable builders, cheapest first (spec: Builder order).

    "model" is "" for an auto agent: Engine.model_for() with no provider has
    nothing to pick, the model is chosen when the agent launches.
    """
    found = []
    for position, agent_id in enumerate(team["builders"]):
        agent = settings.agent(agent_id)
        if agent is None or agent.archived or "direct" not in agent.modes:
            continue
        tier = agent.engine.provider
        found.append((fleet_settings.TIER_COST.get(tier, 9), position,
                      {"agent": agent.id, "name": agent.name, "tier": tier, "model": agent.engine.model_for()}))
    return [entry for _, _, entry in sorted(found, key=lambda item: item[:2])]


def reviewer_engine(builder_model, reviewer_model, review_models, local_endpoint):
    """A local engine to review with instead, when the reviewer would review its own model."""
    if not builder_model or builder_model != reviewer_model:
        return None
    pairs = dict(review_models)
    model = pairs.get(builder_model) or next(
        (m for pair in review_models for m in pair if m != builder_model), "")
    if not model or model == builder_model:
        return None
    return fleet_settings.ResolvedEngine("opencode", "local", model, local_endpoint)
