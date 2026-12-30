import { AgentSettings, FleetLimits } from "./api";
import { FieldMessage, type FieldError } from "./FieldMessage";

type Props = {
  fleet: FleetLimits; agents: AgentSettings[]; error: FieldError | null;
  input: string; label: string; onChange: (fleet: FleetLimits) => void;
};

export function RepairSettings({ fleet, agents, error, input, label, onChange }: Props) {
  const choices = agents.filter((a) => a.id === fleet.repair_contact || (!a.archived && a.modes.includes("direct")));
  return <div className="space-y-3">
    <div>
      <label htmlFor="fleet-watch" className={label}>Repair a red main branch in these repositories</label>
      <textarea id="fleet-watch" rows={3} spellCheck={false} className={input} placeholder="owner/name, one per line"
        aria-describedby="fleet-watch-note" value={(fleet.watch_default_branch ?? []).join("\n")}
        onChange={(e) => onChange({ ...fleet, watch_default_branch: e.target.value.split("\n") })} />
      <FieldMessage error={error} field="fleet.watch_default_branch" name="watch_default_branch" />
    </div>
    <div>
      <label htmlFor="fleet-repair" className={label}>Agent that repairs it</label>
      <select id="fleet-repair" className={input} aria-describedby="fleet-watch-note" value={fleet.repair_contact ?? ""}
        onChange={(e) => onChange({ ...fleet, repair_contact: e.target.value })}>
        <option value="">Nobody, only record a task</option>
        {choices.map((a) => <option key={a.id} value={a.id}>{a.name}{a.archived ? " (archived)" : ""}</option>)}
      </select>
      <FieldMessage error={error} field="fleet.repair_contact" name="repair_contact" />
    </div>
    <p id="fleet-watch-note" className="text-xs text-slate-400">When checks stay red on a listed main branch, Vapula records a task and, if an agent is chosen, has it try one repair. A public repository gets only the task unless the server setup allows its repair. An empty list is off.</p>
  </div>;
}
