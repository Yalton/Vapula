import { type FleetLimits, type UsageGuardProvider } from "./api";
import { FieldMessage, type FieldError } from "./FieldMessage";

const input = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const label = "block text-xs font-medium text-slate-300";
const percent = (value: string) => value === "" ? undefined : Number(value);

/** The weekly and five-hour usage lines of each provider (settings fleet.usage_guard.providers). */
export function UsageLines({ fleet, error, onChange }: {
  fleet: FleetLimits; error: FieldError | null; onChange: (fleet: FleetLimits) => void;
}) {
  const providers = fleet.usage_guard?.providers ?? [];
  const patch = (name: string, next: Partial<UsageGuardProvider>) => onChange({
    ...fleet, usage_guard: { ...fleet.usage_guard, providers: providers.map((p) => p.name === name ? { ...p, ...next } : p) },
  });
  return <fieldset className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.02] p-4">
    <legend className="px-1 text-sm font-semibold text-white">Usage lines</legend>
    <p className="text-xs text-slate-400">Each number is the percent of a provider's allowance already used. At that level, new jobs stop starting on it. An empty week box means no weekly line; an empty five-hour box means 70. A job you asked for may go past the weekly line, but still stops at the five-hour line. A provider with a weekly line also waits when its usage cannot be read.</p>
    {providers.map(({ name, limit_percent, five_hour_limit_percent }) => {
      const title = name.charAt(0).toUpperCase() + name.slice(1);
      return <div key={name} className="grid grid-cols-[3.5rem_1fr_1fr] items-end gap-3">
        <span className="pb-2 text-sm text-slate-200">{title}</span>
        <label className={label}>Week (%)
          <input type="number" min={0} max={100} className={input} aria-label={`${title} weekly line (%)`} placeholder="None"
            value={limit_percent ?? ""} onChange={(e) => patch(name, { limit_percent: percent(e.target.value) })} />
        </label>
        <label className={label}>5 hours (%)
          <input type="number" min={0} max={100} className={input} aria-label={`${title} five-hour line (%)`} placeholder="Default"
            value={five_hour_limit_percent ?? ""} onChange={(e) => patch(name, { five_hour_limit_percent: percent(e.target.value) })} />
        </label>
      </div>;
    })}
    <FieldMessage error={error} field="fleet.usage_guard" name="usage_guard" />
  </fieldset>;
}
