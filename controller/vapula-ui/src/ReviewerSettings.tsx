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
// Smaller text on a phone, so a whole model name shows in its select.
const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-xs sm:text-sm text-slate-100 outline-none focus:border-violet-300/50";
const labelClass = "block text-xs font-medium text-slate-300";

/** agy lists Gemini models by id only: "gemini-4-neon-medium" reads as "Gemini 4 Neon Medium". */
function readableModelName(id: string, name: string) {
  if (name !== id || !id.startsWith("gemini-")) return name;
  return id.split("-").map((w) => (/^[a-z]/.test(w) ? w[0].toUpperCase() + w.slice(1) : w)).join(" ");
}

const sameChoice = (a?: Record<string, string>, b?: Record<string, string>) =>
  JSON.stringify(Object.entries(a ?? {}).sort()) === JSON.stringify(Object.entries(b ?? {}).sort());

type Props = {
  fleet: FleetLimits; saved: FleetLimits; agents: AgentSettings[]; defaults: Record<string, string>;
  error: FieldError | null; busy: boolean; onChange: (fleet: FleetLimits) => void; onSave: () => void;
};

export function ReviewerSettings({ fleet, saved, agents, defaults, error, busy, onChange, onSave }: Props) {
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
  const agentChanged = (fleet.review_agents?.["*"] ?? "") !== (saved.review_agents?.["*"] ?? "");
  const modelChanged = (id: string) => (fleet.review_models?.[id] ?? "") !== (saved.review_models?.[id] ?? "");
  const unsaved = !sameChoice(fleet.review_agents, saved.review_agents) || !sameChoice(fleet.review_models, saved.review_models);
  const reviewerName = active.find((a) => a.id === reviewer || a.handle === reviewer)?.name;
  const reviewerLine = reviewer === "" || !reviewerName
    ? "Each job is reviewed by the agent that did it, in a new session that has not seen the work."
    : `${reviewerName} reviews every job's pull request${ownChoices > 0 ? ", except for agents with their own reviewer" : ""}.`;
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
  const nameOf = (provider: string, id: string) =>
    readableModelName(id, lists[provider]?.models.find((m) => m.id === id)?.name ?? id);

  return <div className="space-y-4 rounded-2xl border border-white/10 bg-white/[0.02] p-4" role="group" aria-labelledby="reviews-title">
    <div className="space-y-1.5">
      <h3 id="reviews-title" className="text-sm font-semibold text-white">Reviews</h3>
      <p className="text-xs text-slate-400">Pull requests are reviewed on the models below. Each agent still codes on its own model.</p>
    </div>
    <div>
      <label htmlFor="review-agent" className={labelClass}>Who reviews{agentChanged && <Changed />}</label>
      <select id="review-agent" className={field} value={reviewer} onChange={(e) => setReviewer(e.target.value)}>
        <option value="">The agent that did the work</option>
        {active.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        {!knownReviewer && <option value={reviewer}>{reviewer} (not an active agent; the author reviews)</option>}
      </select>
      <p className="mt-1 text-xs text-slate-400" data-testid="reviewer-line">{reviewerLine}</p>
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
        <label htmlFor={`review-model-${id}`} className={labelClass}>{name} reviews on{modelChanged(id) && <Changed />}</label>
        {list && offered.length === 0
          ? <input id={`review-model-${id}`} className={field} value={chosen} placeholder={defaultText}
              onChange={(e) => setModel(id, e.target.value.trim())} />
          : <select id={`review-model-${id}`} className={field} value={chosen} disabled={!list}
              onChange={(e) => setModel(id, e.target.value)}>
              <option value="">{list ? defaultText : "Loading models…"}</option>
              {offered.map((m) => <option key={m.id} value={m.id}>{readableModelName(m.id, m.name)}</option>)}
              {chosen && !offered.some((m) => m.id === chosen) && <option value={chosen}>{chosen} (not on {name}'s list now)</option>}
            </select>}
        {list && offered.length === 0 && <p className="mt-1 text-xs text-slate-400">{name}'s model list cannot be read now: type a model name, or leave it empty for the default.</p>}
        <FieldMessage error={error} field={`fleet.review_models.${id}`} name={`review-model-${id}`} />
      </div>;
    })}
    <details className="text-xs text-slate-400">
      <summary className="cursor-pointer text-slate-300">How reviews are chosen</summary>
      <ul className="mt-2 list-disc space-y-1 pl-4">
        <li>An agent that can use more than one provider reviews on a different one from the provider that did the work. A provider out of usage is skipped, in the order Claude, Gemini, Codex, then the local model. Team jobs are reviewed the same way.</li>
        <li>A review by the local model never merges on its own: Claude, Gemini, Codex or you check the work first.</li>
      </ul>
    </details>
    {/* While there are changes the save row stays in view at the bottom of the window. */}
    <div className={`-mx-4 -mb-4 space-y-1 rounded-b-2xl border-t border-white/10 px-4 py-3 ${unsaved ? "sticky bottom-0 z-10 bg-(--surface-card)/95 backdrop-blur" : ""}`}>
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" onClick={onSave} disabled={busy} className={unsaved
          ? "rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50"
          : "rounded-xl border border-white/15 px-4 py-2 text-xs font-medium text-slate-300 hover:bg-white/5 disabled:opacity-50"}>
          {unsaved ? "Save changes" : "Save fleet settings"}
        </button>
        <p role="status" data-testid="reviews-save-status" className={unsaved ? "text-sm font-medium text-amber-200" : "text-xs text-slate-400"}>
          {unsaved ? "Unsaved changes" : "All saved"}
        </p>
      </div>
      <p className="text-[11px] text-slate-500">Saving here saves every fleet setting on this page.</p>
    </div>
  </div>;
}

function Changed() {
  return <span className="ml-2 rounded-full bg-amber-300/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-200">changed</span>;
}
