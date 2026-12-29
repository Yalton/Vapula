import { useEffect, useState } from "react";
import { AgentSettings, api, FleetLimits, ModelsReply } from "./api";
import { FieldMessage, type FieldError } from "./FieldMessage";

// vap-52rg: who reviews the pull requests jobs open, and the model each frontier provider
// reviews on. A review does not need the best model; the default is the provider's
// medium-tier model, computed by vapulad and never saved. The agents' coding models stay.
const PROVIDERS = [
  { id: "claude", name: "Claude" },
  { id: "antigravity", name: "Gemini" },
  { id: "codex", name: "Codex" },
] as const;
// Smaller text on a phone, so a whole model id shows in its select.
const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-xs sm:text-sm text-slate-100 outline-none focus:border-violet-300/50";
const labelClass = "block text-xs font-medium text-slate-300";

type Props = {
  fleet: FleetLimits; agents: AgentSettings[]; defaults: Record<string, string>; error: FieldError | null;
  onChange: (fleet: FleetLimits) => void;
};

export function ReviewerSettings({ fleet, agents, defaults, error, onChange }: Props) {
  const [lists, setLists] = useState<Record<string, ModelsReply>>({});
  useEffect(() => {
    PROVIDERS.forEach(({ id }) => {
      const keep = (reply: ModelsReply) => setLists((known) => ({ ...known, [id]: reply }));
      api.models(id).then(keep).catch(() => keep({ models: [], error: "could not list models" }));
    });
  }, []);
  const active = agents.filter((a) => !a.archived);
  const reviewer = fleet.review_agents?.["*"] ?? "";
  const knownReviewer = reviewer === "" || active.some((a) => a.id === reviewer || a.handle === reviewer);
  const ownChoices = Object.keys(fleet.review_agents ?? {}).filter((k) => k !== "*").length;
  const setReviewer = (value: string) => {
    const next = { ...(fleet.review_agents ?? {}) };
    if (value) next["*"] = value; else delete next["*"];
    onChange({ ...fleet, review_agents: next });
  };
  const setModel = (provider: string, value: string) => {
    const next = { ...(fleet.review_models ?? {}) };
    if (value) next[provider] = value; else delete next[provider];
    onChange({ ...fleet, review_models: next });
  };
  const nameOf = (provider: string, id: string) => lists[provider]?.models.find((m) => m.id === id)?.name ?? id;

  return <div className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.02] p-4" role="group" aria-labelledby="reviews-title">
    <div>
      <h3 id="reviews-title" className="text-sm font-semibold text-white">Reviews</h3>
      <p className="text-xs text-slate-400">Every pull request a job opens is reviewed before it merges. A review does not need the strongest model, so each provider reviews on the model chosen here. The agents keep their own models for coding. An agent that reviews its own work does so in a fresh session.</p>
      <p className="mt-1 text-xs text-slate-300">These choices are saved with the Save fleet settings button at the bottom of this page.</p>
    </div>
    <div>
      <label htmlFor="review-agent" className={labelClass}>Who reviews</label>
      <select id="review-agent" className={field} value={reviewer} onChange={(e) => setReviewer(e.target.value)}>
        <option value="">The agent that did the work</option>
        {active.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        {!knownReviewer && <option value={reviewer}>{reviewer} (not an active agent; the author reviews)</option>}
      </select>
      {ownChoices > 0 && <p className="mt-1 text-xs text-slate-400">{ownChoices === 1 ? "One agent has" : `${ownChoices} agents have`} its own reviewer set in the settings file; that stays as it is.</p>}
      <FieldMessage error={error} field="fleet.review_agents" name="review_agents" />
    </div>
    {PROVIDERS.map(({ id, name }) => {
      const chosen = fleet.review_models?.[id] ?? "";
      const fallback = defaults[id];
      const list = lists[id];
      const offered = list?.models ?? [];
      const defaultText = fallback ? `${nameOf(id, fallback)} (default)` : `The reviewer's own ${name} model (default)`;
      return <div key={id}>
        <label htmlFor={`review-model-${id}`} className={labelClass}>{name} reviews on</label>
        {list && offered.length === 0
          ? <input id={`review-model-${id}`} className={field} value={chosen} placeholder={defaultText}
              onChange={(e) => setModel(id, e.target.value.trim())} />
          : <select id={`review-model-${id}`} className={field} value={chosen} disabled={!list}
              onChange={(e) => setModel(id, e.target.value)}>
              <option value="">{list ? defaultText : "Loading models…"}</option>
              {offered.map((m) => <option key={m.id} value={m.id}>{m.name}{m.id === fallback ? " (the default)" : ""}</option>)}
              {chosen && !offered.some((m) => m.id === chosen) && <option value={chosen}>{chosen} (not on {name}'s list now)</option>}
            </select>}
        {fallback && <p className="mt-1 text-xs text-slate-400">The default is {nameOf(id, fallback)}, {name}'s medium model.</p>}
        {list && offered.length === 0 && <p className="mt-1 text-xs text-slate-400">{name}'s model list cannot be read now: type a model name, or leave it empty for the default.</p>}
        <FieldMessage error={error} field={`fleet.review_models.${id}`} name={`review-model-${id}`} />
      </div>;
    })}
    <ul className="list-disc space-y-1 pl-4 text-xs text-slate-400">
      <li>A reviewer that can use more than one provider reviews on a different provider from the one that wrote the work.</li>
      <li>When a provider is out of usage, the review moves to the next one: Claude, Gemini, Codex, then the local model.</li>
      <li>A review on the local model uses the local model server's model, and its pull request does not merge until a frontier agent or you have checked it.</li>
      <li>Pieces of team jobs are reviewed the same way, with these models.</li>
    </ul>
  </div>;
}
