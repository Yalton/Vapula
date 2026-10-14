import { useEffect, useState } from "react";
import { type Contact, DEFAULT_TEAM_LIMITS, type Team, type TeamLimits, teamLimits } from "./api";
import { FieldMessage, type FieldError } from "./FieldMessage";

// TIER_COST in fleet/settings.py, cheapest first; keep in step. Codex and claude tie, and ties keep the owner's agent order.
const TIER_COST: Record<string, number> = { local: 1, codex: 2, claude: 2, frontier: 3 };
const LOCAL_PROVIDERS = ["local"];
const AUTO_PROVIDERS = ["claude", "codex"];
const input = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const label = "block text-xs font-medium text-slate-300";

/** The agent's engine provider: /api/contacts sets provider for claude and codex agents and files them under tier "frontier". */
export const tierOf = (agent: Contact) => agent.provider ?? agent.tier;

// The engine label ends in the model ("OpenCode · local · qwen3"); local models are never renamed for display.
const modelOf = (agent: Contact) => agent.engine?.split(" · ").pop() ?? "";

const rank = (agent: Contact) => TIER_COST[tierOf(agent)] ?? 9;  // an unknown tier sorts last, as on the server

/** The server's team limits: today's defaults until GET /api/settings answers. */
export function useTeamLimits(): TeamLimits {
  const [limits, setLimits] = useState(DEFAULT_TEAM_LIMITS);
  useEffect(() => {
    let live = true;
    void teamLimits().then((known) => { if (live) setLimits(known); });
    return () => { live = false; };
  }, []);
  return limits;
}

/** default_team in fleet/settings.py: the team a fleet starts with, for *agents* in settings order. */
export function defaultTeam(agents: Contact[], maxDirectWorkers: number, maxBuilders = DEFAULT_TEAM_LIMITS.builders): Team {
  const live = agents.filter((a) => !a.archived);
  const usable = [live.filter((a) => a.modes.includes("direct")), live, agents].find((list) => list.length > 0) ?? [];
  const first = usable[0]?.id ?? "";
  const lead = usable.find((a) => tierOf(a) === "frontier")?.id
    ?? usable.find((a) => AUTO_PROVIDERS.includes(tierOf(a)))?.id ?? first;
  const local = usable.filter((a) => LOCAL_PROVIDERS.includes(tierOf(a)));
  const builders = local.length > 0 ? local.map((a) => a.id) : [lead];
  const models = local.map(modelOf);
  const count = (model: string) => models.filter((m) => m === model).length;
  // Python's max() keeps the first of equals.
  const common = models.reduce((best, m) => (count(m) > count(best) ? m : best), models[0] ?? "");
  const alternatives = local.filter((a) => modelOf(a) !== common);
  const reviewer = alternatives.length > 0
    ? [...alternatives].sort((a, b) => count(modelOf(a)) - count(modelOf(b)))[0].id
    : local.length > 0 && modelOf(usable.find((a) => a.id === lead)!) !== common ? lead : builders[0];
  return { lead, builders: builders.slice(0, maxBuilders), piece_reviewer: reviewer, final_reviewer: lead,
    max_parallel: Math.max(1, Math.min(3, maxDirectWorkers)) };
}

type Role = "lead" | "piece_reviewer" | "final_reviewer";

/** The four team roles and the parallel-piece cap; *error* is the last refused save's field error. */
export function TeamForm({ agents, value, onChange, error, limits }: { agents: Contact[]; value: Team;
  onChange: (team: Team) => void; error: FieldError | null; limits: TeamLimits }) {
  // Only active agents that take direct tasks can work on a team (messenger/team.py check).
  // *agents* is in the owner's settings order, and the sort is stable, so equal costs keep it.
  const live = agents.filter((a) => !a.archived && a.modes.includes("direct")).sort((a, b) => rank(a) - rank(b));
  const unavailable = (id: string) => `${agents.find((a) => a.id === id)?.name ?? id} (unavailable)`;
  const offered = new Set(live.map((a) => a.id));
  const fallbackRoles = [...new Set([value.lead, value.piece_reviewer, value.final_reviewer])]
    .map((id) => agents.find((a) => a.id === id)).filter((a): a is Contact => !!a?.fallback_model);
  const builderModels = new Set(value.builders.map((id) => agents.find((a) => a.id === id)?.engine_model).filter(Boolean));
  const role = (key: Role, title: string) => <div>
    <label htmlFor={`team-${key}`} className={label}>{title}</label>
    <select id={`team-${key}`} className={input} value={value[key]} onChange={(e) => onChange({ ...value, [key]: e.target.value })}>
      {!offered.has(value[key]) && <option value={value[key]}>{unavailable(value[key])}</option>}
      {live.map((a) => <option key={a.id} value={a.id}>{a.name} ({tierOf(a)})</option>)}
    </select>
    <FieldMessage error={error} field={`team.${key}`} name={`team-${key}`} />
  </div>;
  const toggle = (id: string, on: boolean) =>
    onChange({ ...value, builders: on ? [...value.builders, id] : value.builders.filter((b) => b !== id) });
  return <div className="space-y-4">
    {role("lead", "Lead")}
    <fieldset>
      <legend className={label}>Builders</legend>
      <p className="mt-1 text-xs text-slate-400">The lead hands pieces to these, cheapest first.</p>
      <div className="mt-2 space-y-1.5">
        {live.map((a) => <label key={a.id} className="flex items-center gap-2 text-sm text-slate-200">
          <input type="checkbox" data-tier={tierOf(a)} checked={value.builders.includes(a.id)}
            onChange={(e) => toggle(a.id, e.target.checked)} />
          {a.name}
          <span className="rounded-md bg-white/8 px-1.5 py-0.5 text-[11px] text-slate-400">{tierOf(a)}</span>
        </label>)}
        {value.builders.filter((id) => !offered.has(id)).map((id) =>
          <label key={id} className="flex items-center gap-2 text-sm text-slate-400">
            <input type="checkbox" checked onChange={() => toggle(id, false)} />{unavailable(id)}
          </label>)}
      </div>
      {/* "team.builders.<i>" names one builder; it shows here with the list's own errors. */}
      <FieldMessage error={error} field={error?.field.startsWith("team.builders.") ? error.field : "team.builders"} name="team-builders" />
    </fieldset>
    {role("piece_reviewer", "Piece reviewer")}
    {role("final_reviewer", "Final reviewer")}
    {fallbackRoles.map((agent) => <p key={agent.id} role="note" className="rounded-lg border border-amber-400/25 bg-amber-400/8 px-3 py-2 text-xs text-amber-100">
      {agent.name} may run local model {agent.fallback_model} when frontier capacity is exhausted.
      {builderModels.has(agent.fallback_model) && " That is also a selected builder's model, so an independent model may be unavailable for review."}
    </p>)}
    <div>
      <label htmlFor="team-max-parallel" className={label}>Max parallel pieces</label>
      <p className="mt-1 text-xs text-slate-400">At most this many pieces can be active at once, from building through CI. Worker capacity may lower it.</p>
      <input id="team-max-parallel" type="number" min={1} max={limits.max_parallel} className={input} value={value.max_parallel}
        onChange={(e) => onChange({ ...value, max_parallel: Number(e.target.value) })} />
      <FieldMessage error={error} field="team.max_parallel" name="team-max_parallel" />
    </div>
  </div>;
}
